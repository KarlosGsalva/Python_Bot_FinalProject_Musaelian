# Feature Specification — Notifications

**Project:** `Python_Bot_FinalProject_Musaelian`  
**Intended path:** `docs/product/specifications/notifications.md`  
**Parent requirement:** FR-NTF  
**Related requirements:** FR-ID, FR-MOD, FR-SAV, FR-INQ, FR-RNT, FR-DSP, FR-REV, FR-PUB; NFR-01–06, NFR-08; AC-04, AC-05, AC-09  
**Version:** 0.1  
**Date:** 2026-11-27  
**Status:** Draft for owner approval; approved requirements and unresolved decisions are distinguished below.

## 1. Purpose and scope

Provide reliable user notifications for eligible marketplace events and reminders. Persist notification intent, track delivery outcomes, recover interrupted work, respect applicable preferences and minimize duplicate external sends without promising exactly-once Telegram delivery.

This specification owns notification categories, recipient and preference policy, observable delivery behavior and failure handling. The originating feature owns the business event and its eligibility. Architecture documents own event contracts, outbox processing, broker topology, persistence and worker design. Telegram channel publication synchronization belongs to FR-PUB, not this specification. Use [GLOSSARY.md](../GLOSSARY.md) for shared terminology.

## 2. Actors and permissions

- **Recipient:** receives authorized notifications and controls optional subscriptions where the applicable feature permits; notification receipt does not grant access to private marketplace resources.
- **Marketplace Service:** determines business eligibility, the intended recipient and required notification intent using authoritative data.
- **Notification Service / system worker:** processes authorized intent, manages delivery jobs, deduplication, retries and attempt history; cannot invent business events, confirmation statements or administrative decisions.
- **Authorized administrator:** may inspect permitted operational delivery information under applicable administrative permissions. Manual replay or other recovery controls require an approved policy; administrative access is not unrestricted access to private message content.
- **Telegram Gateway:** provides Russian-language user interaction and preference controls where approved; it does not own durable notification delivery state.

Enforce FR-ID, NFR-03 and NFR-04. Derive recipients from authorized business data, not from arbitrary client-supplied Telegram chat identifiers.

## 3. Detailed requirements and invariants

### NTF-001 — Notification categories and recipients

Support the categories required by FR-NTF. The following matrix records established business relationships and explicitly identifies remaining policy decisions; it is not an exhaustive approved event-to-recipient contract.

| Category | Business trigger and recipient | Policy status / owner |
|---|---|---|
| Listing moderation outcome | A committed moderation decision affecting the listing owner; include the applicable rejection reason on rejection. | FR-MOD / MOD-009; exact additional recipients and preference rules: OQ-027. |
| Matching saved-search alert | A qualifying eligible listing matches an opted-in saved search; recipient is its owner. | FR-SAV / SAV-003–006; repeat triggers and business deduplication: OQ-010–011. |
| Incoming inquiry or reply | An accepted in-bot message; recipient is the recorded intended participant. | FR-INQ; notification previews and any delivery preferences: OQ-012, OQ-027. |
| Rental confirmation reminder | A due reminder at 24 or 72 hours after first confirmation when the other participant's response remains outstanding. | FR-RNT / RNT-004; reminder behavior during disputes and downtime: OQ-015, OQ-036. |
| Dispute-related notices | Relevant dispute events, potentially including opening, evidence requests and decisions. | FR-DSP / DSP-008; exact triggers and recipients: OQ-027. |
| Review-related notices | Relevant review or review-moderation events. | FR-REV / REV-010 and FR-MOD; exact triggers and recipients: OQ-027. |

Do not infer additional notices, such as promotional broadcasts, from this matrix. Opening a direct-contact link is not evidence that an inquiry message was sent. A user notification shall not be the authoritative record of a moderation decision, inquiry, rental confirmation, dispute or review.

### NTF-002 — Preferences, eligibility and changes before delivery

Respect applicable opt-ins, opt-outs, consent and recipient eligibility. A saved search with matching alerts disabled shall not generate new matching-alert intent; interactive search remains available according to FR-SAV. Do not assume all notification categories are optional or all are mandatory: the category-specific policy is OQ-027.

Account for business-state and preference changes between intent creation and delivery. A queued intent does not constitute permanent authorization to disclose data. Apply the approved revalidation and cancellation policy to stale or no-longer-eligible work; exact rules and cross-service revalidation contracts remain OQ-010–011, OQ-027 and OQ-034. Do not promise cancellation of an external request already in flight or recall of an acknowledged message.

Access through a notification link shall consult current authoritative authorization and listing eligibility. No historical message or callback may bypass those rules.

### NTF-003 — Durable notification intent

When a committed marketplace change requires a notification, persist the required outbound intent atomically with that business change. A rolled-back change shall not produce a committed success notification. Committed but unpublished work must remain recoverable after process, broker or infrastructure interruption.

The Marketplace Service owns the originating business intent and its outbox record; the Notification Service owns its accepted notification records, delivery jobs and attempt history in its own database. The accepted PostgreSQL Transactional Outbox + RabbitMQ architecture applies. Do not use Redis Pub/Sub alone for required durable delivery. A broker confirmation is evidence of a broker-level outcome, not of Telegram acceptance.

Telegram delivery failure shall not undo a committed listing, inquiry, moderation decision, confirmation, dispute or review. Rental confirmation deadlines are independent of notification success or read status.

### NTF-004 — Internal idempotency and business deduplication

Assign stable identities to logical notification intent and individual delivery attempts. Reprocessing an integration event or concurrent consumption of the same logical work shall not create duplicate internal notification effects. Enforce deduplication durably rather than relying solely on an in-memory flag or short-lived cache.

Transport redelivery and business-level duplication are different problems. A distinct event may still represent the same business alert under FR-SAV, whereas the two approved rental reminder milestones represent distinct logical notifications under RNT-004. Preserve the business-defined cardinality and use the same logical identity across retries. The concrete identifiers, uniqueness constraints and concurrency protocol belong to OQ-010, OQ-034–035 and OQ-037.

Internal deduplication cannot establish exactly-once external sending when an external request has an ambiguous outcome.

### NTF-005 — Delivery lifecycle and acknowledged sends

Record the notification identity, intended recipient, relevant business reference, delivery attempt and outcome, and timezone-aware timestamps. Record successful Telegram acknowledgement evidence, including the returned message identifier when applicable. Restrict access to delivery records and avoid unnecessarily duplicating private payloads.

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

Do not represent an unknown outcome as a definite failure, a successful send, or a user read receipt. Exact transitions, retry scheduling, and terminal states belong to OQ-028 and OQ-035.

### NTF-006 — Bounded retries and recovery

Retry recoverable failures under a bounded policy. Respect applicable provider rate-limit instructions and avoid uncontrolled retry loops. Classify failures based on available evidence: transient infrastructure failures, explicit nonacceptance, permanent errors and ambiguous external outcomes may require different actions. Error mapping, maximum attempts, backoff, expiration and escalation remain OQ-028; do not invent numerical defaults.

Recover pending work after restart and prevent overlapping workers from independently processing the same active delivery job under normal operation. Record retry attempts and preserve the logical identity. Permanent failures or exhausted retry budgets shall not be retried indefinitely. Surface them according to the approved operational escalation policy. Recovery actions must preserve auditability and must not silently reset retry budgets or erase prior acceptance evidence.

### NTF-007 — Ambiguous Telegram delivery outcomes

The MVP explicitly accepts the possibility of duplicate Telegram messages when the application cannot determine whether an external send was accepted. Examples include an interrupted response or a worker crash after Telegram acceptance but before local persistence of the acknowledgement.

An ambiguous attempt may be retried only under the approved bounded policy for unknown outcomes. Record the ambiguity and the retry decision. Do not claim that retrying is always safe or that every duplicate can be detected. Do not resend a durably acknowledged notification merely because the recipient has not responded or the application lacks a read receipt. A new legitimate business event, including a separately scheduled reminder milestone, is not itself a retry of the earlier notification.

### NTF-008 — Notification content and privacy

Render user-facing notifications in Russian. Include only the information needed for the recipient to understand the event and access the relevant authorized workflow. Do not unnecessarily disclose exact coordinates, private conversation text, dispute evidence, contact details, secrets or private bot feedback in notification previews, broker payloads or logs. Escape untrusted content for the chosen Telegram rendering mode and validate callback actions through authoritative authorization.

Exact text, preview length, preference UI, and sensitive-category content rules are open under OQ-012, OQ-027 and OQ-031. Avoid wording that implies an unverified rental occurred or that Telegram acceptance proves the user read a message.

### NTF-009 — Observability and accountability

Provide operational visibility into attempts, acknowledgements, recoverable and terminal failures, unknown outcomes, ambiguous retries and internal deduplication. Monitor reported duplicates separately from internal duplicates prevented. The observed number of unknown outcomes is not the number of actual external duplicates; actual duplicate frequency cannot necessarily be measured exactly.

Use correlation identifiers and sanitized error details. Retain sufficient delivery evidence for permitted recovery and diagnosis according to the eventual retention policy (OQ-031). Use standard Python `logging` only, as required by the main specification. Exact metric names, aggregation windows, thresholds, alerts and recovery procedures belong to OQ-038 and the engineering/operations documents. Do not invent performance targets or measured delivery rates.

## 4. Main workflows

### 4.1. Normal notification

1. The originating use case checks the feature's eligibility and commits the business change and required outbound intent together.
2. The outbox relay publishes the event reliably; the Notification Service accepts it with durable deduplication and recoverable delivery work.
3. Apply the approved current-eligibility and preference policy. Do not send unauthorized content.
4. Attempt Telegram delivery and record the outcome. On successful acknowledgement, persist the message identity and acceptance evidence.
5. Complete internal processing according to the approved acknowledgement and recovery design. No subsequent resend is triggered by unknown read state.

### 4.2. Failure and recovery

1. Recover unpublished intent, undelivered work or interrupted attempts without reversing the original business transaction.
2. Distinguish known rejection/failure, acknowledged acceptance and unknown outcomes using available evidence.
3. Apply the approved bounded retry, suppression, terminal-failure or escalation policy. Preserve previous attempts and deduplication identity.
4. Expose sanitized diagnostics and authorized recovery information. An unknown outcome may cause a duplicate external send under the accepted MVP risk.

### 4.3. Scheduled reminders

Marketplace owns the 24/72-hour reminder milestones and rechecks whether a response is outstanding. Notification Service delivers the resulting eligible intents but does not change rental deadlines or determine confirmation method. Details of missed milestones and disputes follow FR-RNT and OQ-015/OQ-036.

## 5. Technical boundaries

Keep notification delivery policy and application use cases independent of aiogram, RabbitMQ, SQLAlchemy and concrete Telegram adapters. The gateway owns interaction state only. Marketplace and Notification Service retain separate logical databases, credentials, DALs and migration histories; no cross-service database access or shared ORM entities.

The accepted target is PostgreSQL Transactional Outbox + RabbitMQ with publisher confirms, reliable routing, durable consumer processing and recovery. Broker acknowledgement must not discard work before the necessary durable consumer state is committed. Outbox relay claim/retry protocol, unroutable messages, queue/exchange configuration, inbox/job design, locking and acknowledgement timing belong to ADR-002 and integration/data architecture (OQ-034–037). The requirement does not prescribe a worker library, queue count, polling interval, or final database schema. Kafka is outside the initial architecture.

## 6. Acceptance criteria

These scenarios refine AC-04, AC-05 and AC-09. They are acceptance requirements, not executed test results. Policy-dependent expected values must be finalized before implementation of the affected behavior.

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
| AC-NTF-15 / NTF-001,002 | Relevant dispute or review event occurs. | Apply the approved event-to-recipient and consent policy; no unauthorized disclosure or invented mandatory notice. |
| AC-NTF-16 / NTF-003,005,006 | Broker acknowledgement or consumer crash occurs before or after durable job acceptance. | No committed required work is silently lost; broker-level success is not recorded as Telegram acceptance. |

## 7. Unresolved decisions and implementation gates

Refer to [OPEN_QUESTIONS.md](../OPEN_QUESTIONS.md) for the authoritative register.

- **OQ-027:** exact category/event-to-recipient matrix, mandatory vs optional notices, preference defaults, changed consent/eligibility, suppression and message content. Manual resend controls and recipient-unreachable preference handling are proposed clarifications, not approved policies.
- **OQ-028:** failure classification, retry budgets, backoff, expiry, ambiguous-send retry decisions, escalation and authorized manual recovery. No numerical retry values are approved.
- **OQ-010–012, OQ-015:** feature-specific repeat alerts, cancellation, inquiry previews and reminder behavior during disputes or missed milestones.
- **OQ-030–032:** abuse controls, retention/deletion, quantitative targets.
- **OQ-034–038:** integration contracts, outbox/broker protocol, durable scheduling, data design, metrics and operational handling. Broker selection and the accepted duplicate-risk policy are not reopened.

Resolve only the decisions required by the approved implementation task; do not implement unapproved defaults to satisfy tests. The accepted reliability and privacy invariants can be designed and tested independently of unresolved numerical policies.

## 8. Out of scope and related documents

Marketing campaigns, bulk broadcasts, external email/SMS channels, read receipts, guarantees of exactly-once external sending and notification-based proof of rental completion are outside this specification. Telegram channel publication editing, status comments and pinning belong to FR-PUB.

- [Main Technical Specification](../REQUIREMENTS.md) — FR-NTF, NFR-01–06, NFR-08, AC-04, AC-05, AC-09.
- [Identity and Access](identity-and-access.md), [Moderation](moderation.md), [Saved Searches](saved-searches.md), [Inquiries](inquiries.md), [Rental Confirmation](rental-confirmation.md), [Disputes](disputes.md), [Reviews](reviews.md).
- [Documentation Policy](../../engineering/DOCUMENTATION_POLICY.md).

Planned feature reference: `telegram-publications.md`. Planned technical references: `docs/architecture/SYSTEM_ARCHITECTURE.md`, `DATA_ARCHITECTURE.md`, `INTEGRATION_CONTRACTS.md`, `decisions/ADR-002-outbox-and-rabbitmq.md` (under `docs/architecture/`), `docs/engineering/LOGGING_STANDARDS.md`, `SECURITY_STANDARDS.md`, `TESTING_STRATEGY.md` (under `docs/engineering/`), and `docs/operations/RECOVERY.md`. Planned paths do not assert that those files already exist.

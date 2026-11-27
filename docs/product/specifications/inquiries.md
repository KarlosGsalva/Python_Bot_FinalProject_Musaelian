# Feature Specification — Owner Contact and Inquiries

**Project:** `Python_Bot_FinalProject_Musaelian`  
**Intended path:** `docs/product/specifications/inquiries.md`  
**Parent requirement:** FR-INQ  
**Related requirements:** FR-ID, FR-LST, FR-SRC, FR-RNT, FR-DSP, FR-NTF, FR-PUB; NFR-01–06, NFR-08; AC-05, AC-09  
**Version:** 0.1  
**Date:** 2026-11-27  
**Status:** Draft for owner approval; accepted requirements are distinguished from unresolved policies.

## 1. Purpose and scope

Enable a renter to contact the owner of an eligible listing through permitted direct Telegram contact or a private in-bot inquiry. Persist in-bot inquiries and replies independently of Telegram notification success, and restrict access to their recorded participants and explicitly authorized administrative dispute workflows.

This specification owns contact eligibility, contact disclosure, in-bot inquiry and reply behavior, participant access, and business notification intent for incoming messages. Identity and consent management belong to FR-ID, listing eligibility to FR-LST, rental confirmation to FR-RNT, dispute resolution to FR-DSP, and notification delivery to FR-NTF. Use the terminology in [GLOSSARY.md](../GLOSSARY.md).

A direct Telegram conversation is outside the application's message history. Neither an inquiry nor an external contact action establishes that a rental has occurred or that a user is automatically eligible to review it.

## 2. Actors and permissions

- **Renter:** an authenticated registered user eligible to contact the owner of a listing; may initiate permitted contact and participate in their own inquiry conversations.
- **Owner:** the recorded listing owner; may receive and reply to inquiries in which they are a participant, subject to the applicable history and access policy.
- **Participant:** an authenticated actor recorded in the particular inquiry conversation; participation in another conversation or listing does not grant access.
- **Administrator:** may access inquiry information only through explicitly authorized, purpose-limited dispute workflows; administrative status alone does not grant unrestricted conversation access.
- **System worker / Notification Service:** may process authorized notification intent for the intended recipient; does not acquire general access to private conversation history.

The same registered user may be an owner and a renter in different contexts. Apply ID-001, ID-004, ID-006–009 in [identity-and-access.md](identity-and-access.md). Whether owners may initiate an inquiry against their own listing is an additional proposed clarification of OQ-012; do not assume self-inquiries are supported.

## 3. Detailed requirements and invariants

### INQ-001 — Validate current listing eligibility

Allow new owner-contact actions through the application only for listings satisfying current public eligibility under LST-005 in [listings.md](listings.md). For an in-bot inquiry, revalidate listing state and derive the intended owner from authoritative marketplace data when accepting the command, not solely from a previously rendered Telegram message, callback data, search result or user-provided recipient identifier.

Inactive listings shall not accept new inquiries. Draft, pending, rejected and approval-invalidated listings are not eligible for new public inquiries. Reactivation enables new contact only when the listing again satisfies the applicable eligibility and consent rules. Existing conversation access and replies after a listing becomes ineligible are distinct from initiating a new inquiry and require the OQ-012 decision.

A stale listing link must not bypass this check. The application cannot prevent people from using contact information already obtained outside its control.

### INQ-002 — Permitted direct contact

When an eligible listing has permitted contact information available, offer an appropriate direct Telegram contact mechanism. Disclose only the fields allowed by the approved consent and access policy. Storing a Telegram identity or profile field is not permission to expose it publicly. Where direct contact is unavailable or not permitted, the in-bot inquiry mechanism remains available subject to its own eligibility rules.

Validate the contact representation and handle missing or changed contact information without exposing restricted alternatives. The exact permitted fields, required consent, public versus authenticated disclosure, contact-link format and withdrawal behavior remain subject to OQ-001 and OQ-012. A Telegram username link is a candidate mechanism supported by the original user journey; a username is not the authoritative user identifier.

The application shall not claim to have delivered, stored, read, monitored or verified direct messages exchanged outside the bot. Opening a contact link is not evidence of a conversation or completed rental. Do not send a notification claiming that a direct message has been received merely because a contact link was opened.

### INQ-003 — Create and persist a private inquiry

An eligible renter shall be able to submit a private in-bot inquiry to the owner of an eligible listing. Validate authenticated identity, applicable consent, listing eligibility, intended participant relationship, message content and applicable abuse controls before accepting the inquiry.

Persist the accepted message with a stable identity, listing association, authenticated sender, intended recipient, content and timezone-aware timestamp. The record shall not depend on Telegram FSM state or successful external notification delivery. Do not accept a sender or recipient substitution from untrusted input.

The required message format, length, allowed content types, inquiry limits and conversation/thread creation model are unresolved under OQ-012. A text-only initial design is a candidate, not an approved restriction. Attachments, message editing, deletion, forwarding and automatic thread creation are not implied by FR-INQ.

### INQ-004 — Reply within an authorized conversation

A recorded participant shall be able to send a reply within an existing inquiry conversation when permitted by the applicable access policy. Derive the listing association and other participant from the authorized conversation. Persist each accepted reply with its own identity, sender, recipient, content and timestamp, linked to the appropriate conversation.

A reply must not silently become a new inquiry, change the recorded participants, or grant access to a different listing or conversation. Reject invalid or unauthorized operations without modifying accepted history or creating a notification intent.

The behavior of replies after listing deactivation, renewed moderation, consent withdrawal, participant restriction or account removal remains open under OQ-001, OQ-012 and OQ-031. Do not implement an assumed continuation or termination policy for these cases.

### INQ-005 — Retrieve private conversation history

Authorized participants shall be able to retrieve their own persisted in-bot inquiry and reply history, independently of the Telegram notification state. History must identify the associated listing and the attributable messages with sender, recipient and timestamps, without exposing unrelated private records.

Restrict retrieval by conversation participation and applicable account and privacy policies, not merely by a supplied conversation or message identifier. Provide a consistent message order sufficient to understand the exchange. Exact ordering tie-breakers, pagination, conversation grouping, visibility after listing ineligibility and retention are subject to OQ-012 and OQ-031; these details must be approved where they affect user-visible behavior.

Administrative dispute access is governed by INQ-007 and FR-DSP. Listing moderation alone does not grant permission to read private inquiries.

### INQ-006 — Durable incoming-message notification intent

For each accepted inquiry or reply, record the required business notification intent for its intended recipient. Apply the atomic persistence and recoverability requirements of NFR-01 and NFR-02: a committed business message must not be lost or left without its required durable outbound event because of a process crash or broker outage.

Marketplace Service owns the inquiry and the decision that an incoming-message notification is required. Use the accepted PostgreSQL Transactional Outbox and RabbitMQ architecture to communicate the required intent; Notification Service owns delivery processing, deduplication and attempt state. A Telegram delivery failure shall not roll back an already accepted business message.

Repeated processing of the same business message or event must not create duplicate internal notification effects. Distinct legitimate messages must not be collapsed merely because their text is identical. Apply FR-NTF for retry behavior, opt-outs, delivery eligibility and the accepted external ambiguity risk. Do not resend an acknowledged Telegram message solely because its read state is unknown.

Whether a notification may contain a message preview, which details may be exposed and what happens to pending notifications after changes in consent or access are unresolved under OQ-012 and OQ-027. Use only permitted recipient-specific information. An incoming-message alert does not grant access to the associated conversation; access must be checked again when it is opened.

### INQ-007 — Authorized dispute access

Only explicitly authorized administrative dispute workflows may access the private inquiry history needed for a case. Restrict access to the relevant conversation, purpose and permission scope, and record attributable audit information in accordance with NFR-04 and ID-007.

The exact evidence-selection policy, administrative permission granularity, evidence retention, participant visibility and handling of voluntarily submitted external evidence belong to OQ-002, OQ-020 and OQ-031 and the disputes and security specifications. Direct Telegram messages are not automatically available as evidence. Inquiry history may support a dispute but does not by itself prove that a rental occurred.

### INQ-008 — Authorization, validation and abuse controls

Validate actor identity and authorization on every protected command and query. Apply the approved content validation, consent and rate-limit policy to message submission and relevant retrieval actions. Reject unauthorized access, manipulated identifiers and invalid content without leaking private records or creating business side effects.

Treat user-supplied message content as untrusted data. The Telegram adapter must render it safely rather than interpreting user content as trusted formatting, executable instructions or arbitrary callback actions. Do not write message bodies, restricted contact information, credentials or raw private evidence to ordinary operational logs. Apply security and retention requirements to notification payloads, audit records and error responses as well as the authoritative message records.

The quantitative rate limits, enforcement scope, fail-open/fail-closed behavior and content/attachment restrictions are not decided in this specification (OQ-012, OQ-030, OQ-031).

### INQ-009 — Repeated and concurrent operations

Repeated delivery or processing of the same identifiable submission must not create multiple accepted messages or repeated internal notification effects. A separately intended message, even with identical content, must remain distinguishable from a retried operation. The identity and lifetime of the deduplication key belong to the integration and persistence designs (OQ-034, OQ-035, OQ-037).

Enforce listing eligibility and relevant authorization at the authoritative acceptance boundary for new inquiries. Concurrent deactivation, approval invalidation and inquiry creation must not result in a newly accepted inquiry against a listing that was already ineligible at that boundary. The accepted transaction ordering determines whether a preceding inquiry was valid before the listing changed; this does not retroactively invalidate it.

The same consistency principle applies to reply authorization and concurrent access changes under the approved history policy. Failed or rejected operations shall not leave partial message records or required events in an inconsistent state. Implement transaction and concurrency mechanisms in the architecture/DAL, not in Telegram handlers.

## 4. Business workflows

### 4.1. Direct contact

1. Renter opens an eligible listing through an authorized application entry point.
2. The application revalidates listing eligibility and permitted disclosure.
3. If direct contact is available and permitted, present the approved contact mechanism; otherwise offer the in-bot option when eligible.
4. Telegram handles any external conversation; the application does not observe its contents or delivery status.

### 4.2. Submit an inquiry

1. Renter selects the private inquiry option on an eligible listing.
2. Renter provides content supported by the approved message policy.
3. Marketplace validates trusted identity, listing eligibility, intended owner, content, consent and applicable abuse controls.
4. Marketplace commits the business message and required durable notification event atomically.
5. The application reports successful message acceptance only after persistence succeeds; notification delivery proceeds independently.
6. The owner receives an incoming-inquiry alert through the authorized delivery path, subject to FR-NTF, and can access the persisted inquiry under the conversation access policy.

### 4.3. Reply and retrieve history

1. A recorded participant opens the conversation using an authenticated request.
2. Marketplace checks participation and current applicable access policy before returning history.
3. The participant submits a reply; Marketplace derives the recipient and validates the command.
4. Persist the reply and required notification intent atomically.
5. The other participant is notified independently of persistence; either participant may retrieve authorized history under the approved policy.

### 4.4. Listing becomes ineligible or a dispute opens

- Reject any new inquiry once the listing is ineligible at the acceptance boundary.
- Apply the approved OQ-012 policy to viewing or replying to earlier conversations; the precise policy is not yet defined.
- An authorized dispute workflow may request the relevant inquiry evidence under INQ-007. Do not automatically disclose all conversation history on dispute creation.
- Apply FR-NTF to pending alerts; opening a stale alert does not override current authorization.

## 5. Information and validation requirements

These are logical business data needs, not an ORM mapping or database schema.

| Information | Requirement |
|---|---|
| Inquiry/conversation identity | Stable identifier for authorized access and association of replies; threading cardinality remains open. |
| Message identity | Stable identity for accepted message attribution and repeated-processing protection. |
| Listing association | Identifies the listing concerned; resolved from authoritative context. |
| Sender and recipient | Authenticated sender and derived intended recipient; not trusted from arbitrary client input. |
| Message content | Validated according to the approved format and limits; private by default. |
| Message timestamp | Timezone-aware and stored in UTC; not inferred from Telegram notification time. |
| Notification intent | Durable association with the accepted message and intended recipient; transport schema belongs to integration documentation. |
| Administrative access record | Attributable purpose-limited audit information for authorized dispute access; retention policy remains open. |

Validate contact disclosure and message input without silently replacing missing identity, recipient, content or listing information. Do not use Telegram usernames as stable identity keys. Numeric limits, retention, ordering and content-format decisions require explicit approval before policy-dependent implementation.

## 6. Architecture and integration boundaries

Marketplace Service owns the authoritative inquiry and reply records, participant authorization, listing eligibility and durable business events. Telegram Gateway owns interaction state and Russian-language UI, and accesses marketplace capabilities via authorized application contracts; Redis FSM is not durable conversation storage. Notification Service owns delivery jobs and attempts, not the business conversation history. Separate data ownership and no cross-service database access remain mandatory.

Keep domain/application policies independent of Telegram, HTTP, SQLAlchemy and RabbitMQ for core-first verification. Use application ports for persistence, clock and relevant external effects as justified by the domain design. Define aggregate boundaries, message storage, database constraints, queries, transaction ordering, API/event contracts and outbox/broker mechanics in the appropriate architecture documents (OQ-033–035, OQ-037). Do not infer a separate Interaction microservice or a full chat platform from this feature.

## 7. Acceptance criteria

These scenarios refine AC-05 and support AC-09. They are specifications, not executed tests. Expectations depending on unresolved policies must be finalized before implementation of those behaviors.

| ID / traceability | Scenario | Expected behavior |
|---|---|---|
| AC-INQ-01 / INQ-001, INQ-002 | Eligible listing has permitted direct contact and applicable consent. | Show the approved contact mechanism without exposing unpermitted fields. |
| AC-INQ-02 / INQ-002 | Direct contact is missing, restricted or consent does not permit disclosure. | Do not disclose restricted contact data; offer eligible in-bot contact where permitted. |
| AC-INQ-03 / INQ-002 | User opens a direct Telegram contact link. | Do not fabricate stored messages, delivery status or rental confirmation. |
| AC-INQ-04 / INQ-003, INQ-006 | Eligible renter submits a valid in-bot inquiry. | Persist listing, sender, recipient, content and UTC timestamp, plus required durable notification intent. |
| AC-INQ-05 / INQ-001, INQ-003 | New inquiry targets inactive, unapproved or approval-invalidated listing through a stale entry point. | Reject; no new accepted message or incoming-message event. |
| AC-INQ-06 / INQ-003, INQ-008 | Invalid content, unauthorized sender, manipulated recipient or exceeded approved rate limit. | Reject without disclosure or partial business effects; apply approved abuse policy. |
| AC-INQ-07 / INQ-004, INQ-006 | Authorized participant replies within a permitted existing conversation. | Persist the attributable reply with the same association and durable intent for the derived recipient. |
| AC-INQ-08 / INQ-004, INQ-005, INQ-008 | Nonparticipant attempts to retrieve or reply to another conversation using known identifiers. | Deny access and mutation without exposing private history. |
| AC-INQ-09 / INQ-005 | Authorized participant retrieves history after a session restart or failed notification. | Accepted inquiries and replies remain retrievable in a consistent order, subject to access and retention policy. |
| AC-INQ-10 / INQ-001, INQ-004, INQ-005 | Listing becomes inactive with previous conversations present. | New inquiries are prohibited; existing history and replies follow approved OQ-012 policy. |
| AC-INQ-11 / INQ-006 | Process crashes or broker/Telegram fails after business message commit. | Accepted message persists; durable outbound work remains recoverable, subject to delivery policy. |
| AC-INQ-12 / INQ-006, INQ-009 | Submission or event is retried; separate legitimate identical-text messages are sent. | Retry does not duplicate the same internal effect; separate legitimate messages are not conflated. |
| AC-INQ-13 / INQ-001, INQ-009 | Deactivation or approval invalidation races with new inquiry acceptance. | Authoritative ordering preserves eligibility at acceptance; no partial message/event effects. |
| AC-INQ-14 / INQ-007, INQ-008 | Authorized dispute administrator requests relevant history; unrelated moderator or administrator requests private history without explicit permission. | Only the authorized, purpose-limited access succeeds and is attributable; unauthorized access is denied. |
| AC-INQ-15 / INQ-006, INQ-008 | A notification, error, operational log or stale notification entry point could reveal private content. | Restrict disclosure and revalidate access; do not expose prohibited information or claim unknown external read state. |

## 8. Unresolved decisions and implementation gates

Refer to the authoritative [OPEN_QUESTIONS.md](../OPEN_QUESTIONS.md). The following clarify existing entries and do not establish approved defaults:

- **OQ-012:** permitted direct contact fields and disclosure consent; message types and limits; conversation identity/grouping and repeated initial inquiries; history retrieval and replies after listing ineligibility; user-visible ordering and pagination. Self-inquiry behavior, attachments, editing/deletion, and notification-preview policy are additional proposed clarifications, not accepted features or restrictions.
- **OQ-001–002:** consent withdrawal, administrative permissions and account access restrictions.
- **OQ-013–014, OQ-020:** secure rental-reference issuance and binding (including external arrangements), and admissible dispute evidence/access; inquiry existence alone does not determine these policies.
- **OQ-027–028:** notification category rules, opt-outs, changed eligibility before delivery, retry and failure behavior.
- **OQ-030–031:** rate limits, abuse handling, retention, deletion/anonymization and account removal effects on private messages and audit records.
- **OQ-033–035, OQ-037:** domain/transaction boundaries, contracts, outbox processing, deduplication, constraints and persistence design. The approved service boundaries and RabbitMQ choice are not reopened.

Unresolved decisions block only dependent behavior. Do not hard-code provisional limits, invent a chat threading policy or weaken authorization to complete a task. Independently specified and approved core behavior may be designed and verified within a bounded task.

## 9. Out of scope and related documents

This feature does not introduce payment processing, booking, rental inventory allocation, a general-purpose messaging platform, external chat ingestion, read receipts, delivery guarantees for direct Telegram messages or automatic rental verification. Message attachments, editing, deletion and other extended chat functionality require explicit product decisions; they are not approved by this draft.

- [Main Technical Specification](../REQUIREMENTS.md) — FR-INQ, FR-NTF, AC-05, AC-09.
- [Glossary](../GLOSSARY.md), [Open Questions](../OPEN_QUESTIONS.md).
- [Identity and Access](identity-and-access.md), [Listings](listings.md), [Listing Search](listing-search.md).
- [Documentation Policy](../../engineering/DOCUMENTATION_POLICY.md).

Planned feature references: `rental-confirmation.md`, `disputes.md`, `reviews.md`, `notifications.md`, `telegram-publications.md`. Planned architecture references: `SYSTEM_ARCHITECTURE.md`, `CONTEXT_MAP.md`, `DOMAIN_MODEL.md`, `DATA_ARCHITECTURE.md`, `INTEGRATION_CONTRACTS.md`, `decisions/ADR-002-outbox-and-rabbitmq.md` under `docs/architecture/`, and applicable engineering standards. Planned references do not assert that the files already exist.

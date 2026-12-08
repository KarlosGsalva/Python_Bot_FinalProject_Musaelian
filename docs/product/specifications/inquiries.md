# Feature Specification — Owner Contact and Inquiries

**Project:** `Python_Bot_FinalProject_Musaelian`\
**Parent requirement:** FR-INQ\
**Related requirements:** FR-ID, FR-LST, FR-SRC, FR-RNT, FR-DSP, FR-MOD, FR-NTF, FR-PUB; NFR-01–06, NFR-08; AC-05, AC-09, AC-12, AC-13\
**Version:** 0.2\
**Date:** 2026-12-07\
**Status:** Reflects owner-approved requirements and policies; explicitly unresolved decisions are not authorized implementation defaults.

## 1. Purpose and scope

Enable a renter to contact the owner of an eligible listing through permitted direct contact or a private in-bot inquiry. Persist in-bot inquiries and replies independently of Telegram notification success, and restrict access to authorized participants and explicitly authorized, purpose-limited dispute or safety/privacy report workflows.

This specification owns contact eligibility, contact disclosure, in-bot inquiry and reply behavior, participant access, and business notification intent for incoming messages. Identity and consent management belong to FR-ID, listing eligibility to FR-LST, rental confirmation to FR-RNT, dispute resolution to FR-DSP, safety and privacy report handling to FR-MOD, and notification delivery to FR-NTF. Use the terminology in [GLOSSARY.md](../GLOSSARY.md).

Direct communications outside the bot are outside the application's message history. Neither an inquiry nor an external contact action establishes that a rental has occurred or that a user is automatically eligible to review it.

## 2. Actors and permissions

- **Renter:** an authenticated registered user eligible to contact the owner of a listing; may initiate permitted contact and participate in their own inquiry conversations.
- **Owner:** the recorded listing owner; may receive and reply to inquiries in which they are a participant, subject to the applicable history and access policy.
- **Participant:** an authenticated actor recorded in the particular inquiry conversation; participation in another conversation or listing does not grant access.
- **Administrator:** an actor with the applicable explicit permission under ID-007. Administrative access is limited to necessary evidence reads for a specific dispute or safety/privacy report. Reply authority follows participant eligibility under INQ-004.
- **System worker / Notification Service:** may process authorized notification intent for the intended recipient; does not acquire general access to private conversation history.

The same registered user may be an owner and a renter in different contexts. Apply ID-001, ID-003–004 and ID-006–010 in [identity-and-access.md](identity-and-access.md). Whether owners may initiate an inquiry against their own listing is an additional proposed clarification of OQ-012; do not assume self-inquiries are supported.

## 3. Detailed requirements and invariants

### INQ-001 — Validate current listing eligibility

Allow new owner-contact actions through the application only for listings satisfying current public eligibility under LST-005 in [listings.md](listings.md). For an in-bot inquiry, revalidate listing state and derive the intended owner from authoritative marketplace data when accepting the command, not solely from a previously rendered Telegram message, callback data, search result or user-provided recipient identifier.

Inactive, draft, pending, rejected, approval-invalidated, administratively restricted and permanently deleted listings shall not accept new inquiries. Apply all four conditions of LST-005, including existence and absence of applicable administrative restrictions. Apply current actor restrictions under ID-010 independently of listing eligibility. Republication enables new contact only when the listing again satisfies the applicable eligibility and consent rules. Existing conversation access and replies after a listing becomes ineligible are distinct from initiating a new inquiry and require the OQ-012 decision.

A stale listing link must not bypass this check. The application cannot prevent people from using contact information already obtained outside its control.

### INQ-002 — Permitted direct contact

When an eligible listing has permitted direct contact information available, offer the approved direct contact mechanism. Disclose only fields allowed by the applicable consent and access policy. Where direct contact is unavailable or not permitted, the in-bot inquiry mechanism remains available subject to its own eligibility rules.

Phone number and email address are optional registration data under ID-002. Keep contact details private by default and require separate explicit consent for direct contact disclosure under ID-003–004. Authorization to use an optional contact detail for dispute-decision notification fallback under FR-NTF does not authorize disclosure to other marketplace users. Withholding direct-disclosure consent does not invalidate registration or otherwise eligible in-bot contact.

Revalidate applicable consent, current contact data, listing eligibility and actor authorization before disclosure. Do not expose missing, restricted or no-longer-authorized fields. The application cannot recall information previously obtained outside its control. A Telegram username link is a candidate mechanism; a username is not the authoritative user identifier.

The exact permitted direct contact fields and mechanisms, public versus authenticated disclosure, consent recording and withdrawal effects, and whether an in-bot-only contact route satisfies the mandatory listing contact-information requirement in LST-002 remain open under OQ-001, OQ-003 and OQ-012. Optional phone and email collection does not establish either field as an approved listing contact method or mandatory listing content.

The application shall not claim to have delivered, stored, read, monitored or verified direct messages exchanged outside the bot. Opening a contact link is not evidence of a conversation or completed rental. Do not send a notification claiming that a direct message has been received merely because a contact link was opened.

### INQ-003 — Create and persist a private inquiry

An eligible renter shall be able to submit a private in-bot inquiry to the owner of an eligible listing. Validate authenticated identity, applicable consent, listing eligibility, intended participant relationship, message content, current applicable account/feature restrictions and abuse controls before accepting the inquiry.

Persist the accepted message with a stable identity, listing association, authenticated sender, intended recipient, content and timezone-aware timestamp. The record shall not depend on Telegram FSM state or successful external notification delivery. Do not accept a sender or recipient substitution from untrusted input.

The required message format, length, allowed content types, inquiry limits and conversation/thread creation model are unresolved under OQ-012. A text-only initial design is a candidate, not an approved restriction. Attachments, message editing, deletion, forwarding and automatic thread creation are not implied by FR-INQ.

### INQ-004 — Reply within an authorized conversation

A recorded participant shall be able to send a reply within an existing inquiry conversation when permitted by the applicable access policy. Derive the listing association and other participant from the authorized conversation. Persist each accepted reply with its own identity, sender, recipient, content and timestamp, linked to the appropriate conversation.

A reply must not silently become a new inquiry, change the recorded participants, or grant access to a different listing or conversation. Reject invalid or unauthorized operations without modifying accepted history or creating a notification intent.

The behavior of replies after unpublishing, permanent deletion, renewed moderation, consent withdrawal, participant restriction or account removal remains open under OQ-001, OQ-012 and OQ-031. Do not implement an assumed continuation or termination policy for these cases.

### INQ-005 — Retrieve private conversation history

Authorized participants shall be able to retrieve their own persisted in-bot inquiry and reply history, independently of the Telegram notification state. History must identify the associated listing and the attributable messages with sender, recipient and timestamps, without exposing unrelated private records.

Restrict retrieval by conversation participation and applicable account and privacy policies, not merely by a supplied conversation or message identifier. Provide a consistent message order sufficient to understand the exchange. Exact ordering tie-breakers, pagination, conversation grouping, visibility after listing ineligibility and retention are subject to OQ-012 and OQ-031; these details must be approved where they affect user-visible behavior.

Administrative case access is governed by INQ-007, FR-DSP and FR-MOD. Listing moderation alone does not grant permission to read private inquiries.

### INQ-006 — Durable incoming-message notification intent

For each accepted inquiry or reply, record the required business notification intent for its intended recipient. Apply the atomic persistence and recoverability requirements of NFR-01 and NFR-02: a committed business message must not be lost or left without its required durable outbound event because of a process crash or broker outage.

Marketplace Service owns the inquiry and the decision that an incoming-message notification is required. Use the accepted PostgreSQL Transactional Outbox and RabbitMQ architecture to communicate the required intent; Notification Service owns delivery processing, deduplication and attempt state. A Telegram delivery failure shall not roll back an already accepted business message.

Repeated processing of the same business message or event must not create duplicate internal notification effects. Distinct legitimate messages must not be collapsed merely because their text is identical. Apply FR-NTF for retry behavior, opt-outs, delivery eligibility and the accepted external ambiguity risk. Do not resend an acknowledged Telegram message solely because its read state is unknown.

Whether a notification may contain a message preview, which details may be exposed and what happens to pending notifications after changes in consent or access are unresolved under OQ-012 and OQ-027. Use only permitted recipient-specific information. An incoming-message alert does not grant access to the associated conversation; access must be checked again when it is opened.

### INQ-007 — Authorized case access

An administrator with explicit authorization for a dispute or safety/privacy report investigation may read only the relevant private in-bot messages and necessary case context. Restrict access to the relevant conversation, purpose and permission scope, and record attributable audit information under NFR-04 and ID-007. For reports, apply INQ-010 and MOD-014. Deny unrelated browsing and replies attempted through evidence-access authority.

The exact evidence-selection policy, administrative permission granularity, evidence retention, participant visibility and handling of voluntarily submitted external evidence belong to OQ-002, OQ-020 and OQ-031 and the owning dispute, moderation and security specifications. Direct communications outside the bot are not automatically available as evidence. Inquiry history may support a case but does not by itself prove that a rental occurred.

### INQ-008 — Authorization, validation and abuse controls

Validate actor identity and authorization on every protected command and query. Apply the approved content validation, consent, applicable account/feature restrictions under ID-010 and rate-limit policy to message submission and relevant retrieval actions. Reject unauthorized access, manipulated identifiers and invalid content without leaking private records or creating business side effects.

Treat user-supplied message content as untrusted data. The Telegram adapter must render it safely rather than interpreting user content as trusted formatting, executable instructions or arbitrary callback actions. Do not write message bodies, restricted contact information, credentials or raw private evidence to ordinary operational logs. Apply security and retention requirements to notification payloads, audit records and error responses as well as the authoritative message records.

Automatic rate limits are preventive controls; warnings, temporary feature restrictions and temporary or permanent account suspension follow ID-010. The quantitative limits, enforcement scope, backend-failure behavior, sanction effects on existing conversations and content/attachment restrictions remain open (OQ-002, OQ-012, OQ-030, OQ-031).

### INQ-009 — Repeated and concurrent operations

Repeated delivery or processing of the same identifiable submission must not create multiple accepted messages or repeated internal notification effects. A separately intended message, even with identical content, must remain distinguishable from a retried operation. The identity and lifetime of the deduplication key belong to the integration and persistence designs (OQ-034, OQ-035, OQ-037).

Enforce listing eligibility and relevant authorization at the authoritative acceptance boundary for new inquiries. Concurrent unpublishing, permanent deletion, approval invalidation, applicable administrative restrictions and inquiry creation must not result in a newly accepted inquiry against a listing that was already ineligible at that boundary. The accepted transaction ordering determines whether a preceding inquiry was valid before the listing changed; this does not retroactively invalidate it.

The same consistency principle applies to reply authorization and concurrent access changes under the approved history policy. Failed or rejected operations shall not leave partial message records or required events in an inconsistent state. Implement transaction and concurrency mechanisms in the architecture/DAL, not in Telegram handlers.

### INQ-010 — Safety and privacy reports concerning inquiries

Support reporting of private in-bot messages and users through the independent safety and privacy report mechanism in MOD-011–014. Apply its approved report categories, mandatory category and reason, optional evidence, priority, duplicate prevention, confidentiality and administrative review rules. Do not apply ordinary dispute submission deadlines to such reports.

Only administrators with applicable explicit authorization may inspect the reported message and necessary context for handling the report. Record attributable access and administrative actions. Do not automatically expose entire conversation histories, reporter identity, contact details or evidence to the reported user. Neither a moderation role nor the existence of a report grants unrestricted access.

Retain the minimum case information needed for existing reports and applicable dispute rights, independently of listing or reported-content deletion, subject to the approved lifecycle and applicable privacy and retention policies in FR-DSP and FR-MOD. This requirement does not introduce message deletion functionality or decide general participant access to historical conversations.

Report submission alone shall not impose sanctions. Apply current authorized restrictions under ID-010; suspended users retain the restricted reporting mechanism under FR-MOD. This access does not imply ordinary inquiry, reply or history access. Exact report-evidence retention and effects of sanctions on existing conversations remain open.

## 4. Business workflows

### 4.1. Direct contact

1. Renter opens an eligible listing through an authorized application entry point.
2. The application revalidates listing eligibility and permitted disclosure.
3. If direct contact is available and permitted, present the approved contact mechanism; otherwise offer the in-bot option when eligible.
4. The external contact channel handles any subsequent communication; the application does not observe its contents or delivery status.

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

### 4.4. Listing becomes ineligible or a case opens

- Reject any new inquiry once the listing is ineligible at the acceptance boundary.
- Apply the eventual approved OQ-012 and OQ-031 policy to viewing or replying to earlier conversations, including after deletion or applicable account restrictions; the precise policy remains open.
- An authorized dispute or safety/privacy report workflow may access necessary inquiry evidence under INQ-007 and INQ-010. Preserve applicable case rights and required historical context without restoring the listing. Do not automatically disclose all conversation history on case creation.
- Apply FR-NTF to pending alerts; opening a stale alert does not override current authorization.

### 4.5. Report a private in-bot message

1. The user accesses the authorized reporting mechanism and identifies the relevant message or user under FR-MOD. Suspended users use the restricted reporting mechanism.
2. Validate the report under MOD-011, including the category, reason and any voluntarily supplied evidence.
3. Persist an eligible report; the moderation workflow assesses priority and reviews it with purpose-limited access. Submission alone does not impose sanctions.
4. Apply only authorized decisions under MOD-013 and ID-010. Protect reporter confidentiality, audit sensitive access and notify the reporter under MOD-014 and FR-NTF.

## 5. Information and validation requirements

These are logical business data needs, not an ORM mapping or database schema.

| Information | Requirement |
|---|---|
| Inquiry/conversation identity | Stable identifier for authorized access and association of replies; threading cardinality remains open. |
| Message identity | Stable identity for accepted message attribution and repeated-processing protection. |
| Listing association | Identifies the listing concerned; resolved from authoritative context. Preserve necessary historical association for applicable cases without restoring a deleted listing. |
| Sender and recipient | Authenticated sender and derived intended recipient; not trusted from arbitrary client input. |
| Message content | Validated according to the approved format and limits; private by default. |
| Message timestamp | Timezone-aware and stored in UTC; not inferred from Telegram notification time. |
| Notification intent | Durable association with the accepted message and intended recipient; transport schema belongs to integration documentation. |
| Administrative access record | Attributable purpose-limited audit information for authorized dispute or safety/privacy report access; retention policy remains open. |

Validate contact disclosure and message input without silently replacing missing identity, recipient, content or listing information. Do not use Telegram usernames as stable identity keys. Numeric limits, retention, ordering and content-format decisions require explicit approval before policy-dependent implementation.

## 6. Architecture and integration boundaries

Marketplace Service owns the authoritative inquiry and reply records, participant authorization, listing eligibility and durable business events. Telegram Gateway owns interaction state and Russian-language UI, and accesses marketplace capabilities via authorized application contracts; Redis FSM is not durable conversation storage. Notification Service owns delivery jobs and attempts, not the business conversation history. Separate data ownership and no cross-service database access remain mandatory.

Keep domain/application policies independent of Telegram, HTTP, SQLAlchemy and RabbitMQ for core-first verification. Use application ports for persistence, clock and relevant external effects as justified by the domain design. Define aggregate boundaries, message storage, database constraints, queries, transaction ordering, API/event contracts and outbox/broker mechanics in the appropriate architecture documents (OQ-033–035, OQ-037). Do not infer a separate Interaction microservice or a full chat platform from this feature.

## 7. Acceptance criteria

These scenarios refine AC-05 and support AC-09, AC-12 and AC-13. They are specifications, not executed tests. Expectations depending on unresolved policies must be finalized before implementation of those behaviors.

| ID / traceability | Scenario | Expected behavior |
|---|---|---|
| AC-INQ-01 / INQ-001, INQ-002 | Eligible listing has permitted direct contact and applicable consent. | Show the approved contact mechanism without exposing unpermitted fields. |
| AC-INQ-02 / INQ-002 | Direct contact is missing, restricted or consent does not permit disclosure. | Do not disclose restricted contact data; offer eligible in-bot contact where permitted. |
| AC-INQ-03 / INQ-002 | User opens a direct Telegram contact link. | Do not fabricate stored messages, delivery status or rental confirmation. |
| AC-INQ-04 / INQ-003, INQ-006 | Eligible renter submits a valid in-bot inquiry. | Persist listing, sender, recipient, content and UTC timestamp, plus required durable notification intent. |
| AC-INQ-05 / INQ-001, INQ-003 | New inquiry targets an unpublished, unapproved, approval-invalidated, administratively restricted or permanently deleted listing through a stale entry point. | Reject; no new accepted message or incoming-message event. |
| AC-INQ-06 / INQ-003, INQ-008 | Invalid content, unauthorized sender, manipulated recipient or exceeded approved rate limit. | Reject without disclosure or partial business effects; apply approved abuse policy. |
| AC-INQ-07 / INQ-004, INQ-006 | Authorized participant replies within a permitted existing conversation. | Persist the attributable reply with the same association and durable intent for the derived recipient. |
| AC-INQ-08 / INQ-004, INQ-005, INQ-008 | Nonparticipant attempts to retrieve or reply to another conversation using known identifiers. | Deny access and mutation without exposing private history. |
| AC-INQ-09 / INQ-005 | Authorized participant retrieves history after a session restart or failed notification. | Accepted inquiries and replies remain retrievable in a consistent order, subject to access and retention policy. |
| AC-INQ-10 / INQ-001, INQ-004, INQ-005 | Listing is unpublished or permanently deleted with previous conversations present. | New inquiries are prohibited; existing history and replies follow the applicable OQ-012 and OQ-031 policy once approved. |
| AC-INQ-11 / INQ-006 | Process crashes or broker/Telegram fails after business message commit. | Accepted message persists; durable outbound work remains recoverable, subject to delivery policy. |
| AC-INQ-12 / INQ-006, INQ-009 | Submission or event is retried; separate legitimate identical-text messages are sent. | Retry does not duplicate the same internal effect; separate legitimate messages are not conflated. |
| AC-INQ-13 / INQ-001, INQ-009 | Unpublishing, deletion, approval invalidation or an applicable administrative restriction races with new inquiry acceptance. | Authoritative ordering preserves eligibility at acceptance; no partial message/event effects. |
| AC-INQ-14 / INQ-004, INQ-007, INQ-008 | An authorized dispute administrator reads relevant messages. A moderator without case permission attempts a read, and the authorized administrator attempts an unrelated read or a reply under evidence-access authority. | Allow and audit only the necessary case read. Deny all other attempts without disclosing unrelated history, storing a reply or creating its notification intent. |
| AC-INQ-15 / INQ-006, INQ-008 | A notification, error, operational log or stale notification entry point could reveal private content. | Restrict disclosure and revalidate access; do not expose prohibited information or claim unknown external read state. |
| AC-INQ-16 / INQ-002 | A registered user has no phone or email, or provides a contact detail only for authorized service communication without direct disclosure consent. | Optional contacts are not required for registration or otherwise eligible in-bot contact. Do not expose the detail or treat fallback authorization as disclosure consent. |
| AC-INQ-17 / INQ-001, INQ-002 | A previously rendered contact option is used after disclosure authorization is no longer valid or listing eligibility is lost. | Revalidate before new disclosure or contact; do not expose restricted data or allow new inquiries against an ineligible listing. |
| AC-INQ-18 / INQ-004, INQ-007, INQ-010 | A private message is reported. An authorized case reviewer requests necessary context, then attempts to read unrelated history or reply under evidence-access authority. An unrelated moderator attempts access. | Allow and audit only the necessary case read. Deny unrelated or unauthorized access and replies without creating message or notification effects. Protect reporter identity and evidence from automatic disclosure. |
| AC-INQ-19 / INQ-008, INQ-010 | A user is subject to an applicable inquiry restriction or account suspension and attempts an ordinary inquiry or a safety report. | Enforce the applicable restriction; preserve restricted reporting access for suspended users. Report submission does not impose a new sanction or restore ordinary access. |
| AC-INQ-20 / INQ-007, INQ-010 | A listing is permanently deleted while a related dispute or message report exists. | Preserve the case and necessary historical context under FR-DSP and FR-MOD, subject to applicable retention rules. Do not restore listing access or decide unresolved general history/reply rights. |

## 8. Unresolved decisions and implementation gates

Refer to the authoritative [OPEN_QUESTIONS.md](../OPEN_QUESTIONS.md). The following identify remaining policy dependencies and do not establish approved defaults:

- **OQ-012:** permitted direct contact fields, mechanisms, disclosure and withdrawal details (separate explicit disclosure consent is already required); whether in-bot-only contact satisfies LST-002 (coordinate with OQ-003); message types and limits; conversation identity/grouping and repeated initial inquiries; history retrieval and replies after listing ineligibility; user-visible ordering and pagination. Self-inquiry behavior, attachments, editing/deletion, and notification-preview policy are additional proposed clarifications, not accepted features or restrictions.
- **OQ-001–002:** remaining consent lifecycle and administrative permission assignments. Optional phone/email is already approved.
- **OQ-013–014, OQ-020:** secure rental-reference issuance and binding (including external arrangements), and admissible dispute evidence/access; coordinate safety report evidence access with FR-MOD; inquiry existence alone does not determine these policies.
- **OQ-027–028:** notification category rules, opt-outs, changed eligibility before delivery, retry and failure behavior.
- **OQ-030–031:** rate limits, detailed abuse handling, retention, deletion/anonymization and account removal effects on private messages, report evidence and audit records. Preserve applicable dispute rights and existing cases under FR-DSP and FR-MOD.
- **OQ-033–035, OQ-037:** domain/transaction boundaries, contracts, outbox processing, deduplication, constraints and persistence design. The approved service boundaries and RabbitMQ choice are not reopened.
- **OQ-045:** sanction effects on ordinary conversation access, including existing history and replies.
- **OQ-046:** private-message report handling and the details of restricted reporting interaction for suspended users under INQ-010 and FR-MOD. Restricted reporting submission is already approved.

Unresolved decisions block only dependent behavior. Do not hard-code provisional limits, invent a chat threading policy or weaken authorization to complete a task. Independently specified and approved core behavior may be designed and verified within a bounded task.

## 9. Out of scope and related documents

This feature does not introduce payment processing, booking, rental inventory allocation, a general-purpose messaging platform, external chat ingestion, read receipts, delivery guarantees for direct Telegram messages or automatic rental verification. Message attachments, editing, deletion and other extended chat functionality require explicit product decisions; they are not approved by this specification.

- [Main Technical Specification](../REQUIREMENTS.md) — FR-INQ, FR-NTF, FR-MOD, AC-05, AC-09, AC-12, AC-13.
- [Glossary](../GLOSSARY.md), [Open Questions](../OPEN_QUESTIONS.md).
- [Identity and Access](identity-and-access.md), [Listings](listings.md), [Listing Search](listing-search.md).

Related features: [Rental confirmation](rental-confirmation.md), [Disputes](disputes.md), [Moderation](moderation.md), [Reviews](reviews.md), [Notifications](notifications.md), [Telegram publications](telegram-publications.md). Applicable architecture and engineering documents own the technical design and verification standards. No implementation or runtime verification is asserted.

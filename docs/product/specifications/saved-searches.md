# Feature Specification — Saved Searches

**Project:** `Python_Bot_FinalProject_Musaelian`  
**Intended path:** `docs/product/specifications/saved-searches.md`  
**Parent requirement:** FR-SAV  
**Related requirements:** FR-ID, FR-LST, FR-MOD, FR-SRC, FR-GEO, FR-NTF, FR-PUB; NFR-01–06, NFR-08; AC-04, AC-09  
**Version:** 0.1  
**Date:** 2026-11-27  
**Status:** Draft for owner approval; accepted requirements are distinguished from unresolved policies.

## 1. Purpose and scope

Allow registered users to persist, reuse, modify and remove search criteria and control whether they receive alerts about newly eligible matching rental listings. Saved searches shall use the same matching semantics as interactive discovery rather than a separate approximation of those semantics.

This specification owns saved-search management, alert subscription and business eligibility for matching alerts. Search predicate semantics belong to FR-SRC, geographic rules to FR-GEO, monetary rules to FR-LST, and notification delivery to FR-NTF. Physical persistence, event schemas and broker topology belong to architecture documentation. Use the terminology in [GLOSSARY.md](../GLOSSARY.md).

## 2. Actors and permissions

- **Registered user:** may create, view, reuse, edit and remove their own saved searches and control their matching-alert subscriptions.
- **Listing owner:** may use saved searches as a registered user; ownership of a listing does not authorize access to other users' saved searches.
- **System worker:** may evaluate relevant saved searches and record eligible matching-alert intent under authorized application workflows. It must not bypass listing visibility, subscription or consent rules.
- **Notification Service:** handles accepted notification intent under FR-NTF. It does not decide marketplace matching or own saved-search criteria.

Enforce trusted actor identity, applicable consent and resource ownership according to [identity-and-access.md](identity-and-access.md). Do not expose saved-search criteria to listing owners, other subscribers or public listing viewers. Administrative access, where required, is subject to OQ-002 and the applicable privacy policy.

## 3. Detailed requirements and invariants

### SAV-001 — Create and persist a saved search

A registered user shall be able to save a supported combination of listing-search filters. Associate each saved search with its authenticated owner and a stable identity. Persist sufficient validated criteria to reproduce the approved match predicate, independently of the current Telegram FSM session.

A saved search may contain supported keyword, city/location, radius and price-bound criteria as defined by SRC-002 in [listing-search.md](listing-search.md). Search-center and location data shall follow [geolocation.md](geolocation.md). Money and price compatibility shall follow LST-003 in [listings.md](listings.md).

Use the same validation and normalization rules as interactive search. Reject invalid criteria rather than silently removing a filter. Filterless searches, defaults and limits remain governed by OQ-004 and OQ-006–009. The maximum number of saved searches, naming requirements and treatment of equivalent saved criteria are not approved; clarify these under OQ-011.

### SAV-002 — View, reuse, edit and remove

Users shall be able to retrieve their own saved searches and run an interactive search using the stored criteria. Reusing a saved search shall evaluate current listing eligibility and current matching semantics; it must not return a cached historical result as authoritative. A saved search is not a snapshot of matching listings.

An authorized owner shall be able to modify the stored criteria and remove the saved search. Validate replacement criteria before accepting a change. Invalid or unauthorized changes shall not alter the previously accepted state. Apply current subscription rules independently of the stored criteria.

The effects of editing criteria on previously recorded matches, initial matching of existing listings, and alerts already scheduled are subject to OQ-010 and OQ-011. Removal from the user's manageable searches is required; physical deletion, audit retention and anonymization mechanisms remain subject to OQ-031.

### SAV-003 — Matching-alert subscription

Users shall be able to control whether matching alerts are enabled for their own saved searches. Persist the effective subscription choice and enforce applicable consent and notification eligibility rules.

A saved search without enabled matching alerts shall remain usable for interactive discovery but shall not generate new matching-alert intent while opted out. Creating or editing a saved search must not silently bypass an existing opt-out or applicable consent restriction.

The initial subscription default, subscription granularity, re-enablement behavior and effect of opt-out or deletion on already queued alerts require approval under OQ-011 and OQ-027. Do not assume that delivery of already accepted external messages can be cancelled or recalled. A subscription change must not be treated as permission to send historical alerts without an approved policy.

### SAV-004 — Evaluate qualifying listing changes

A qualifying newly approved or published listing shall be evaluated against relevant saved searches in accordance with FR-SAV. A listing may generate a matching alert only if it is eligible for public discovery under LST-005 and SRC-001 and satisfies the saved criteria under SRC-006.

Draft, pending, rejected, inactive or approval-invalidated listings shall not qualify. Material edits requiring renewed moderation shall not generate alerts while the changed content is ineligible. Listing eligibility must not depend solely on an old approval event or Telegram publication.

The precise alert-trigger boundary (approval versus publication), handling of delayed or out-of-order events, and repeat-alert eligibility on material edits, repeated approvals and reactivation shall be defined under OQ-010 with FR-LST, FR-MOD and FR-PUB. Do not require successful external publication as an additional trigger condition unless that policy is approved. Multiple signals about the same business transition must not automatically cause duplicate alerts.

### SAV-005 — Reuse the shared matching policy

Given equivalent validated criteria and the same authoritative listing state, interactive search and saved-search matching shall agree on whether that listing matches. Apply all requested filters, including geographic and price compatibility rules, without silently weakening criteria to produce additional alerts.

City-only listings without usable coordinates may satisfy city-based criteria, but shall not match a radius filter without suitable coordinates under FR-GEO. Invalid or no-longer-supported criteria must not be silently broadened; the behavior when catalog or validation policy changes requires clarification under OQ-006–009 and OQ-011.

Interactive result ordering and pagination shall not independently restrict matching-alert eligibility. A match is necessary but not sufficient for an alert: also evaluate subscription, applicable consent, listing visibility and the approved repeat-alert policy.

### SAV-006 — Distinguish match eligibility and deduplication

A matching alert is a business notification intent, not an automatic consequence of every successful predicate evaluation. Before recording a new intent, enforce the approved business eligibility and deduplication scope.

Repeated handling of the same event or logical operation shall not create duplicate internal effects. This technical idempotency requirement is distinct from the business policy for legitimate new alerts. OQ-010 must define whether repeated approval, a newly qualifying edit, reactivation, overlapping saved searches, or a changed saved search permits a further alert to the same recipient about the same listing. Do not choose a permanent recipient/listing or saved-search/listing uniqueness scope before this decision.

Concurrency between matching, subscription changes and listing state changes shall preserve applicable invariants. Use authoritative state rather than a stale event snapshot alone when determining current business eligibility. The exact claim, ordering, versioning and transactional design belongs to architecture documentation; unresolved business timing and cancellation rules must be agreed before implementing affected paths.

### SAV-007 — Durable notification handoff

Persist required outbound notification intent consistently with marketplace business processing under NFR-01, NFR-02 and the accepted PostgreSQL Transactional Outbox + RabbitMQ architecture. Ensure that committed work requiring asynchronous processing is recoverable after interruption and that failed transactions cannot produce successful business effects.

The Marketplace Service owns saved searches and the decision to generate an eligible matching alert. The Notification Service owns delivery, delivery deduplication, retry policy and recorded delivery outcomes. Do not introduce cross-service database access or shared ORM entities. Integration events, message contracts, job identities and durable processing mechanisms belong to the architecture documents.

Notification failure shall not undo a committed saved search or listing change. Internal deduplication does not guarantee exactly-once external Telegram delivery. Follow FR-NTF for bounded retries, unknown external outcomes and monitoring; never resend an acknowledged Telegram message merely because read state is unknown.

### SAV-008 — Changes before delivery and safe alert content

The notification workflow shall account for current business eligibility and subscription rules when processing matching alerts. An outdated event shall not be treated as permanent authorization to expose a listing. Define the concrete policy and cross-service revalidation mechanism for queued alerts under OQ-010, OQ-011, OQ-027 and OQ-034; do not assert that a send already in progress can always be cancelled.

A matching alert shall identify the relevant eligible listing using only permitted information and provide a way to access authoritative current listing details. Revalidate public listing eligibility on access; an old notification link must not bypass FR-LST, FR-SRC or FR-INQ. Exact message formatting remains unspecified. Do not expose precise private coordinates, restricted contact details or another user's saved criteria in alerts, logs or integration messages unnecessarily.

### SAV-009 — Validation, authorization and failure responses

Invalid criteria, unauthorized access, missing resources, and infrastructure failures shall be handled without corrupting stored criteria or producing unauthorized notification intent. Provide meaningful Russian-language feedback for user-facing operations. Distinguish a successful saved search with no current matches from an execution failure.

Apply abuse controls and privacy rules under NFR-03–04, OQ-030 and OQ-031. Exact quota, rate limits and retention periods require approval. Never use a user-supplied identifier alone as proof of ownership.

## 4. Main workflows

### 4.1. Save and manage search criteria

1. Establish trusted identity and applicable permissions.
2. Collect or reuse search criteria and validate them with the shared search policy.
3. Apply the approved saved-search limits and subscription choice.
4. Persist the authorized change and return a meaningful Russian-language response.
5. Allow the owner to retrieve, reuse, edit or remove the saved search without requiring the original Telegram session.

### 4.2. Evaluate a qualifying listing

1. Receive or recover a qualifying marketplace transition under the approved OQ-010 policy.
2. Establish the current authoritative listing state and public eligibility.
3. Identify relevant saved searches using the approved matching policy; apply effective subscriptions and consent.
4. Evaluate the repeat-alert policy and internal idempotency before recording a durable intent for each eligible communication.
5. Hand off intent reliably under FR-NTF; delivery outcomes do not change the matching predicate.

This workflow expresses business responsibilities, not a required SQL query plan, synchronous approval transaction, queue topology or worker implementation.

### 4.3. Modify or disable a saved search while matching is in progress

1. Authorize and persist the owner's change using the applicable validation policy.
2. Ensure subsequent matching decisions respect the updated criteria and effective subscription.
3. Apply the approved handling of existing and queued intent; OQ-010, OQ-011 and OQ-027 remain decision gates.
4. Treat already accepted external sends separately from pending internal work. Any later listing access still revalidates authoritative public eligibility.

## 5. Business eligibility summary

| Condition | New matching-alert behavior |
|---|---|
| Current listing is not approved and active | Ineligible. |
| Listing fails any applicable search criterion | Ineligible. |
| Saved search is opted out or applicable consent forbids the alert | Ineligible. |
| Eligible listing matches an opted-in saved search and a qualifying trigger occurs | Evaluate approved business deduplication and remaining eligibility rules. |
| Same logical event is delivered repeatedly | No duplicate internal processing effects. |
| Reapproval, reactivation, overlapping searches, or changed criteria | OQ-010; no unapproved repeat-alert rule. |
| Subscription or listing changes after intent is queued | OQ-011, OQ-027 and OQ-010; apply approved current-eligibility policy. |

## 6. Technical boundaries

Model saved-search management and matching in the Discovery capability of Marketplace Service. Keep core business behavior independent of aiogram, Redis, SQLAlchemy, PostGIS, RabbitMQ and Telegram delivery adapters. Reuse approved search matching semantics through appropriate application/domain boundaries; avoid duplicated predicates that can diverge between interactive search and background matching.

PostgreSQL/PostGIS is the target marketplace persistence infrastructure. Matching query design, indexes, candidate selection, batch processing, transaction boundaries, outbox relay, event contracts and cross-service revalidation shall be specified and tested in the appropriate architecture artifacts. This specification does not prescribe a polling interval, retry schedule, broker queue, database table or latency target.

## 7. Acceptance criteria

These scenarios refine AC-04 and support AC-03 and AC-09. Policy-dependent expected values must be finalized after the referenced open decisions are resolved. These are acceptance requirements, not executed test results.

| ID / traceability | Scenario | Expected behavior |
|---|---|---|
| AC-SAV-01 / SAV-001 | Registered user saves valid supported combined criteria. | Criteria and ownership persist; the search can be retrieved independently of the original session. |
| AC-SAV-02 / SAV-001, SAV-002 | Create or edit with invalid criteria. | Reject the invalid operation without silently dropping filters or overwriting valid prior criteria. |
| AC-SAV-03 / SAV-002, SAV-009 | Another user attempts to view, modify, remove or change subscription for a saved search. | Unauthorized access is rejected; no protected data or state change is exposed. |
| AC-SAV-04 / SAV-002 | Owner reuses a saved search after listing state changes. | Current interactive results respect current eligibility and matching rules. |
| AC-SAV-05 / SAV-003 | Owner opts out and subsequently runs the saved search; a new qualifying listing appears. | Interactive reuse remains possible; no new matching-alert intent is generated for the opted-out search. |
| AC-SAV-06 / SAV-004, SAV-006 | Qualifying approved active listing matches an opted-in search with applicable consent and no business exclusion. | A durable matching-alert intent is created under the approved trigger and deduplication policy. |
| AC-SAV-07 / SAV-004, SAV-005 | Listing is inactive, unapproved, or fails one requested criterion. | No new eligible matching-alert intent is generated. |
| AC-SAV-08 / SAV-005 | Interactive and saved search evaluate identical criteria and listing state. | The underlying match decisions agree, including missing coordinates and incompatible price cases. |
| AC-SAV-09 / SAV-006, SAV-007 | Same qualifying event is retried or processed concurrently. | No duplicate internal processing effects; approved alert cardinality is preserved. |
| AC-SAV-10 / SAV-006 | Reapproval, reactivation, criteria edit or overlapping searches occurs. | Alert generation follows approved OQ-010 policy; no implicit duplicate-alert rule. |
| AC-SAV-11 / SAV-003, SAV-008 | Owner opts out or removes search while an intent is queued; listing also may become inactive. | Pending work follows approved OQ-011/OQ-027/OQ-010 policy; stale notification access cannot bypass public eligibility. |
| AC-SAV-12 / SAV-007 | Process fails after committed intent or delivery fails. | Required work is recoverable; committed business state remains intact. FR-NTF governs delivery retries. |
| AC-SAV-13 / SAV-008 | Alert contains a listing associated with private coordinates or restricted contact information. | Only permitted information is disclosed; current eligibility is checked on access. |
| AC-SAV-14 / SAV-002, SAV-009 | Owner removes a saved search; or a valid saved search has no matches. | Removed search is no longer available for normal management or new matching; empty results are distinguishable from execution failures. |

## 8. Unresolved decisions and implementation gates

Refer to [OPEN_QUESTIONS.md](../OPEN_QUESTIONS.md) for the authoritative register. The following clarifications do not introduce approved defaults:

- **OQ-010:** qualifying trigger timing, repeat approvals, material edits, reactivation, overlapping searches, business deduplication scope, effect of changing criteria, whether existing listings are evaluated on creation or re-enablement, and handling delayed listing changes. Initial matching of existing listings and overlapping-search behavior are proposed clarifications of this existing question.
- **OQ-011:** limits, names, equivalent saved searches, subscription granularity/defaults, queued alert behavior after opt-out or removal, and handling criteria invalidated by catalog/policy changes. Naming and equivalent-search rules are additional proposed clarifications, not approved rules.
- **OQ-004, OQ-006–009:** money, catalog, coordinates, radius, keyword semantics and compatible search criteria.
- **OQ-001–002, OQ-027–028, OQ-030–031:** consent, administrative access, notification categories and retry policy, abuse controls, retention and deletion.
- **OQ-033–037:** domain boundaries, contracts, outbox/broker processing, scheduling and persistence design as applicable; the accepted RabbitMQ decision is not reopened.

Unresolved questions block only the behavior that depends on their answers. Core behavior with sufficient approved rules may be designed and tested independently. Do not implement unapproved defaults to make an acceptance test pass.

## 9. Out of scope and related documents

This feature does not own physical search implementation, notification transport, Telegram channel synchronization, external geocoding, personalized recommendations, or ranking by user behavior. No such additional product features are approved by this specification.

- [Main Technical Specification](../REQUIREMENTS.md) — FR-SAV, FR-SRC, FR-NTF, AC-04, AC-09.
- [Glossary](../GLOSSARY.md) and [Open Questions](../OPEN_QUESTIONS.md).
- [Identity and Access](identity-and-access.md), [Listings](listings.md), [Moderation](moderation.md), [Listing Search](listing-search.md), [Geolocation](geolocation.md).
- [Documentation Policy](../../engineering/DOCUMENTATION_POLICY.md).

Planned feature references: `notifications.md`, `telegram-publications.md`, `inquiries.md`. Planned technical references: `docs/architecture/SYSTEM_ARCHITECTURE.md`, `CONTEXT_MAP.md`, `DOMAIN_MODEL.md`, `DATA_ARCHITECTURE.md`, `INTEGRATION_CONTRACTS.md`, `decisions/ADR-002-outbox-and-rabbitmq.md` (under `docs/architecture/`), and applicable engineering standards. Planned references do not assert that the files already exist.

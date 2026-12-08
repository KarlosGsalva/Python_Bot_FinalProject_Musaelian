# Feature Specification — Listing Management

**Project:** `Python_Bot_FinalProject_Musaelian`\
**Parent requirement:** FR-LST\
**Related requirements:** FR-ID, FR-MOD, FR-SRC, FR-GEO, FR-SAV, FR-INQ, FR-RNT, FR-DSP, FR-REV, FR-PUB; NFR-01–04, NFR-08; AC-02, AC-06, AC-08, AC-12, AC-13\
**Version:** 0.2\
**Date:** 2026-12-07\
**Status:** Requirements baseline reflecting owner-approved decisions; unresolved policies remain explicitly open.

## 1. Purpose and scope

Allow registered users to offer physical items for rent and manage their own listings through the Russian-language Telegram interface. This specification owns listing content, owner-controlled lifecycle operations, price representation and the authoritative listing eligibility rule.

A listing is an offer, not a reservation, rental contract, inventory allocation or Telegram channel message. Use the domain terminology in [GLOSSARY.md](../GLOSSARY.md). Moderation decisions, search matching, contact disclosure and external publication synchronization are governed by their respective feature specifications.

## 2. Actors and permissions

- **Owner:** a registered user who creates a listing and may manage that listing, subject to applicable consent and authorization.
- **Renter:** a registered user who may discover eligible listings and initiate permitted contact or inquiries; cannot edit another user's listing.
- **Moderator:** an explicitly authorized administrator who reviews submissions or unpublishes within granted permissions under FR-MOD. Unpublishing authority does not confer owner-edit or permanent deletion authority, including for the SUPER_MODERATOR. Temporary protective measures for safety and privacy reports follow FR-MOD.
- **System worker:** a restricted service actor that processes authorized downstream effects; cannot bypass listing eligibility or impersonate an owner.

Ownership is contextual. The same user may own one listing and seek to rent another. Common identity and access rules are defined in [identity-and-access.md](identity-and-access.md).

## 3. Detailed requirements and invariants

### LST-001 — Creation and ownership

An authenticated, authorized owner shall be able to create a listing and save it as a draft. The listing shall have an authoritative association with its owner and an identity that distinguishes it from other listings. The owner association shall be established from trusted application identity, not an untrusted form or callback value.

A draft shall not be publicly discoverable or eligible for initial Telegram publication. Draft completeness and submission validation are separate concerns; the minimum draft fields remain open under OQ-003.

### LST-002 — Listing content

Submission requires the title, description, rental price, applicable rental terms, location, and permitted contact information defined by FR-LST. OQ-003 governs additional fields, validation details, and which information an incomplete draft may omit.

| Content | Requirement or boundary |
|---|---|
| Title and description | Describe the item offered for rental; validate against approved content and field constraints. |
| Rental price | Exact decimal monetary value with explicit currency and rental-period unit; see LST-003. |
| Rental terms | Applicable conditions of the offer; precise supported fields remain open. |
| Location | Validated city and, when supplied and applicable, coordinates; governed by FR-GEO. |
| Contact information | Only permitted contact information under FR-INQ and applicable consent; storing contact data does not authorize disclosure. Phone and email are optional registration fields and require separate explicit consent for direct disclosure. The permitted listing contact options remain governed by FR-INQ and OQ-012. |
| Photos, category and other public content | Material edits when supported; required/optional status, limits and exact supported fields remain open under OQ-003. |

Reject invalid submissions according to the approved field rules. Do not prescribe arbitrary text lengths, photo counts, category taxonomies, defaults or mandatory profile fields before approval.

### LST-003 — Price per rental-period unit

Store the price as an exact decimal amount with an explicit currency and one selected rental-period unit, such as an hour or a day. The amount is the price for one unit. The marketplace does not manage rental duration or date ranges, convert between rental-period units, or calculate transaction totals.

Accept finite, non-negative amounts. Zero is a valid price for a free rental, with an explicit currency and rental-period unit. Do not impose a business-defined maximum price. Reject negative and non-finite amounts. Use Decimal in application code and NUMERIC in PostgreSQL; technical representation limits shall not be presented as a business maximum. Supported currencies and units, precision, rounding, and technical representation limits remain open under OQ-004.

Discovery and saved searches shall apply the same approved monetary semantics, including zero-price matches when the criteria are satisfied. Do not directly compare incompatible currencies or rental-period units or perform automatic conversions. Mixed-unit presentation and ordering remain open under OQ-004.

### LST-004 — Submission for moderation

An owner shall be able to submit their own listing after satisfying applicable submission validation and consent requirements. Submission requests moderation; it is not approval and shall not grant public visibility.

The owner may correct a rejected listing and resubmit it. Rejection requires a recorded reason and owner notification under FR-MOD. Withdrawal and pending-submission concurrency behavior remain open under OQ-005. Invalid or unauthorized submissions shall not change authoritative listing state.

### LST-005 — Public eligibility

Public discovery, public listing details, Telegram channel publication and new inquiries require that the listing exists, is active, has valid approval of its current public content and is not subject to an administrative restriction preventing public access or new inquiries. All conditions must hold. Activation alone shall not substitute for approval, and approval alone shall not override unpublishing or applicable restrictions.

This rule applies to searches, public detail links and stale Telegram entry points. Revalidate authoritative listing state when serving public requests or accepting new inquiries. Search, saved-search matching, public contact, inquiry and publication specifications may impose additional applicable constraints but must not weaken this rule. Loss of eligibility blocks public access and new inquiries immediately; external synchronization is asynchronous under LST-009. Authorized temporary protective measures under FR-MOD must be reflected in the authoritative eligibility rule when they restrict the listing. Submitting a report alone does not hide a listing or impose a restriction. The effects of account-level sanctions on existing listings remain open under FR-ID; do not infer automatic unpublishing from account suspension.

### LST-006 — Editing

An authorized owner shall be able to edit their own listing. Validate changes before persistence. A material edit is a change to owner-controlled public content, including title, description, photos, category, location, public contact information, public offer conditions, price, currency or rental-period unit when those fields are supported. Changes to private preferences or system-managed timestamps alone are not material public edits.

A material edit of approved public content shall require renewed moderation. Once the change is successfully persisted, public eligibility under LST-005 shall be lost atomically, including public details and new inquiries, until all eligibility conditions are satisfied again. Do not continue exposing the previously approved version as a public fallback. Renewed moderation is mandatory even when the approved listing is currently inactive; republication shall not bypass it.

The exact workflow for draft versus immediate resubmission of changed content, and for editing an already pending submission, remains to be resolved with FR-MOD under OQ-005. Do not invalidate approval on a failed validation or unauthorized edit. The field policies govern how to recognize unchanged content.

### LST-007 — Unpublishing

Owners may unpublish their own listings. Administrators may unpublish within their moderation permissions. A successful unpublishing shall immediately remove the listing from public discovery and prevent new inquiries against it. Unpublishing alone is not a material content edit and shall not require renewed moderation by itself.

Unpublishing is reversible. The listing remains available to its owner to edit and request republication. Unpublishing alone leaves the listing and any existing rental confirmation in place. Access to previous conversations and retention rules belong to FR-INQ and NFR-04 (OQ-012, OQ-031). The applicable unpublishing behavior for unapproved or pending listings must be coordinated with FR-MOD (OQ-005).

### LST-008 — Republication

An authorized owner shall be able to request republication of their own listing. An unchanged previously approved listing may return to public discovery without renewed moderation only if approval remains valid and applicable eligibility requirements are satisfied.

Republication shall not restore public visibility to changed, rejected, unapproved or no-longer-valid content without the required approval. Administrative restrictions remain in force across edits and republication requests. Their removal requires separately authorized action under FR-MOD and OQ-002. Republication does not itself create a second listing or authorize a duplicate channel publication or saved-search alert.

### LST-009 — External effects and authoritative state

Persist listing business changes and required outbound event intent atomically under NFR-02 and the accepted Transactional Outbox architecture. External Telegram synchronization and notifications are separate from authoritative listing state.

A Telegram editing, commenting, pinning or delivery failure shall not restore visibility to an ineligible listing or undo a committed unpublishing or permanent deletion. FR-PUB owns external synchronization, status comments and failure handling; FR-SAV owns matching and repeat-alert eligibility; FR-NTF owns delivery policy. Do not specify broker routing keys, event payloads or SQL schemas here.

### LST-010 — Authorization, repeated operations and consistency

Check trusted actor identity, resource ownership, applicable consent and current listing eligibility at the application boundary. UI visibility and possession of a listing ID are not authorization.

Invalid or unauthorized commands shall not persist the requested listing change or create its business event. Repeated requests shall not cause duplicate business effects. Concurrent edits, moderation, activation, restrictions and deletion shall preserve all LST-005 eligibility conditions. A stale approval of an earlier version shall not authorize changed content.

The detailed conflict resolution and optimistic/pessimistic concurrency mechanism remain open under OQ-005 and OQ-037. Apply explicit transaction boundaries and appropriate database constraints when implementing persistence; do not select an ORM version field or lock strategy in this product specification.

### LST-011 — Permanent owner-requested deletion

Upon an authorized owner request, physically remove the listing without a restoration path. Unpublishing remains a separate reversible action. No administrator, including the SUPER_MODERATOR, may hard-delete another user's listing under administrative authority. Prevent deleted listings from being retrieved through public, owner-management, or historical publication links, republished by stale operations, or used to start a new inquiry.

Persist required publication-update intent with the deletion so FR-PUB can mark any existing Telegram publication as deleted and disable its inquiry entry points where supported. External failures must not restore authoritative access. Owner and renter reputation must survive the deletion.

Deletion shall not terminate existing rental-confirmation or dispute records or invalidate applicable dispute rights. Preserve the necessary association with the recorded owner, renter, and rental confirmation or disputed review, independently of the listing lifecycle, under FR-RNT and FR-DSP. An existing safety or privacy report shall also remain available for resolution under FR-MOD. Retain only the historical listing context necessary for these purposes, subject to approved privacy and retention policies; such context is not a restorable listing or a public listing representation.

The effects on listing reviews, including eligibility for a first or recreated listing review after permanent deletion, remain open under FR-REV and OQ-023. Effects on existing conversations and replies, detailed retention and anonymization, audit and moderation records, outbox and publication references, and external media remain open under the applicable feature specifications and OQ-012, OQ-020, OQ-029, OQ-031 and OQ-037. The approved preservation of dispute rights, case records and user reputation is not open.

## 4. Business workflows

### 4.1. Create and submit

1. The owner enters listing creation and supplies the applicable content.
2. The application validates actor identity, ownership context and input under the approved field policy.
3. The owner may save a nonpublic draft or submit valid content for moderation.
4. Persist the authorized change and required event intent; present the resulting status in Russian.
5. The moderation workflow handles the submission under FR-MOD. Only an eligible approval permits discovery.

### 4.2. Edit approved content

1. The owner selects their listing and proposes a change.
2. The application validates the actor, current listing state and proposed content.
3. Determine whether the change affects owner-controlled public content.
4. Persist a valid material change with renewed moderation required and public eligibility removed atomically.
5. Synchronize downstream representations according to FR-PUB. Return to discovery only when LST-005 is satisfied again.

### 4.3. Unpublish and request republication

1. The owner or an administrator with the applicable moderation permission requests unpublishing.
2. After authorization and validation, persist the inactive state and required downstream event intent.
3. Public discovery and new inquiries are blocked; external synchronization proceeds independently.
4. If the owner later requests republication, check the current content and validity of its approval.
5. Restore discovery only when LST-005 is satisfied.

### 4.4. Permanent owner-requested deletion

1. The owner requests permanent deletion of their own listing.
2. Verify trusted identity, ownership and applicable authorization.
3. Physically remove the listing and persist required outbound event intent within the authoritative consistency boundary. Preserve the independent records and applicable rights required by LST-011.
4. Block public details, listing-management access, new inquiries and stale republication attempts against the deleted listing.
5. Synchronize existing external representations under FR-PUB; handle failures without reversing deletion.

## 5. Lifecycle and visibility model

The following are conceptual business conditions, not a prescribed enum or database schema. Approval and activation are distinct concerns; an approved listing can be inactive.

| Condition | Public discovery | New inquiry |
|---|---|---|
| Draft | No | No |
| Submitted / awaiting moderation | No | No |
| Rejected | No | No |
| Existing listing, approved current content, active, valid approval, no applicable administrative restriction | Eligible | Eligible subject to FR-INQ |
| Approved current content, inactive | No | No |
| Materially edited content awaiting renewed approval | No | No |
| Approval no longer valid or administrative restriction applies | No | No |
| Permanently deleted | No | No |

The initial activation condition, complete transition matrix for nonapproved listings and approval invalidation operations remain subject to FR-MOD and owner clarification. Do not infer an implementation status enum from the table. The public eligibility predicate is an invariant regardless of the chosen state representation.

## 6. Validation, privacy and failure handling

- Apply approved field limits, price policy and geographic validation consistently to creation, edit and submission. Distinguish validation of a partial draft from validation for submission.
- Reject unauthorized reads or mutations of private listing records. Owners may manage their own nonpublic listings; administrative access requires appropriate permissions.
- Public responses shall expose only permitted contact and location information. Precise private location and sensitive content shall not be disclosed through search, stale links, logs or error messages.
- Enforce applicable sanctions and preventive restrictions under FR-ID and abuse controls under NFR-03. Thresholds, backend-failure behavior and the detailed effects of account-level sanctions on existing listings remain open.
- If a business transaction fails, do not report that the requested listing change succeeded. External publication or delivery failure after a committed change shall be handled by downstream recovery without reversing authoritative eligibility.
- Apply LST-011 to permanent owner-requested listing deletion, including preservation of applicable dispute rights and existing cases. Detailed dependent-record retention, anonymization and account removal remain open under OQ-031 and relevant feature policies.

## 7. Acceptance criteria

These are required behavioral acceptance scenarios, not executed tests. Cases depending on unresolved policies must be completed when those policies are approved.

| ID / references | Scenario | Expected result |
|---|---|---|
| AC-LST-01 / LST-001 | Authorized user creates a valid draft | Listing persists with correct ownership and is nonpublic. |
| AC-LST-02 / LST-002–004 | Owner submits valid content under the approved field policy | Submission is accepted for moderation; no public visibility before approval. |
| AC-LST-03 / LST-002–004 | Submission omits mandatory listing content or violates an approved field or price constraint | Submission is rejected; no invalid state or corresponding success event persists. |
| AC-LST-04 / LST-005 | Eligible listing versus draft, rejected, inactive, restricted or deleted listing | Only the eligible listing is discoverable. Even an approved active restricted listing is not publicly accessible or eligible for new inquiries. Stale links and saved-search matching enforce LST-005. |
| AC-LST-05 / LST-006 | Owner changes approved public price or description | Changed content requires renewed moderation; discovery, public details and new inquiries are blocked at commit until LST-005 is satisfied again. |
| AC-LST-06 / LST-006 | Owner changes only private preferences, without public-content changes | No renewed moderation solely due to that change. |
| AC-LST-07 / LST-007 | Owner unpublishes an approved active listing | Public discovery and new inquiries are blocked even if Telegram synchronization fails. |
| AC-LST-08 / LST-008 | Owner requests republication of unchanged content with valid approval | Listing may become discoverable without a new moderation decision if no applicable administrative restriction remains. |
| AC-LST-09 / LST-006,008 | Owner attempts to republish changed or no-longer-approved content | No public visibility without valid approval of current content. |
| AC-LST-10 / LST-001,010 | Another user attempts to edit, submit or unpublish the owner's listing | Authorization fails; no unauthorized business mutation or effect. |
| AC-LST-11 / LST-010 | A repeated command or stale moderation decision races with an edit | No duplicate business effect or public exposure of ineligible content, including when activation, restriction or deletion races with approval. |
| AC-LST-12 / LST-009 | Database commit succeeds but external synchronization fails, or the transaction itself fails | Committed business state remains authoritative and required event intent recoverable; failed transactions do not produce successful business effects. |
| AC-LST-13 / LST-007,008 | Authorized administrator unpublishes a listing under a moderation restriction. The owner edits and requests republication | Owner retains edit and request access. Public visibility stays blocked until restrictions are cleared by an authorized actor and current approval and active status permit it. |
| AC-LST-14 / LST-011 | Owner permanently deletes their published listing; a historical link or stale republication command is used | Listing is physically removed and cannot be restored, exposed or used for new inquiries. Publication update is recoverable, and owner and renter reputation remain intact. |
| AC-LST-15 / LST-011 | Another user or any administrator, including the SUPER_MODERATOR, requests permanent deletion of a listing they do not own | Request is denied and the listing remains unchanged. |
| AC-LST-16 / LST-003,006 | Owner supplies a decimal amount, currency and period unit, then changes the unit on approved content | Price stays exact and applies to one selected unit. The unit change requires renewed moderation. No period conversion or transaction total is calculated. |
| AC-LST-17 / LST-003 | Owner submits otherwise valid free and high-value listings, using supported currency, period and exact technically representable amounts | Zero is accepted; no business-defined maximum is applied. Free listings can match applicable price filters. |
| AC-LST-18 / LST-003 | Owner submits or edits a listing using a negative or non-finite amount | Validation rejects the amount without persisting an invalid price or a successful business effect. |
| AC-LST-19 / LST-011 | Owner permanently deletes a listing with an existing rental confirmation, an open dispute or report, or an unexpired applicable dispute right | The listing cannot be restored or publicly accessed. Existing confirmation and case records, user reputation and applicable dispute rights survive; retained historical context is private and limited to the applicable policies. |
| AC-LST-20 / LST-005,009 | A safety or privacy report is submitted, then an authorized moderator applies a protective visibility restriction | Submission alone does not hide the listing. The authorized restriction immediately blocks public details and new inquiries, independently of external synchronization; stale approval and republication cannot bypass it. |

Verification should include pure domain/application tests for lifecycle invariants, PostgreSQL integration tests for atomicity and concurrency, and relevant cross-feature contract and Telegram flow checks once those layers exist. Test strategy and coverage requirements belong to the engineering standards.

## 8. Open decisions and dependencies

The central register [OPEN_QUESTIONS.md](../OPEN_QUESTIONS.md) owns tracking and resolution. This section identifies dependencies; it does not create defaults or resolve them.

- **OQ-003:** additional fields, field validation and limits, and which information incomplete drafts may omit. FR-LST establishes the mandatory submission content.
- **OQ-004:** supported currencies and periods, precision, rounding, technical representation limits and mixed-unit result presentation. Free rentals and the absence of a business-defined maximum are approved; incompatible prices must not be directly compared.
- **OQ-002, OQ-046:** administrative permission grants and restriction-removal authority. OQ-046 governs the procedure for lifting a temporary protective measure under FR-MOD.
- **OQ-005:** withdrawal, concurrent changes and the exact submission/activation transition workflow. Rejection reasons and owner notification are already required.
- **OQ-006–008:** geographic coverage, coordinate semantics and radius policy; consult the register and FR-GEO.
- **OQ-010, OQ-012:** repeat-alert eligibility and permitted contact/history access.
- **OQ-023:** eligibility for a first or recreated listing review after permanent listing deletion under FR-REV and LST-011.
- **OQ-029, OQ-039:** Telegram publication synchronization policy and actual editing/comment/pinning capability.
- **OQ-020, OQ-030, OQ-031, OQ-037:** detailed evidence and retention policies, abuse controls, deletion/anonymization of dependent records and persistence/concurrency design.

- **OQ-045:** effects of account sanctions on existing listings and owner-management actions under FR-ID. ID-010 and LST-011 govern approved sanctions and the preservation of dispute rights and records, respectively.

Content equality and explicit resubmission after material edits depend on the approved field and moderation policies.

## 9. Related documents and exclusions

Existing references: [REQUIREMENTS.md](../REQUIREMENTS.md), [GLOSSARY.md](../GLOSSARY.md), [OPEN_QUESTIONS.md](../OPEN_QUESTIONS.md), and [identity-and-access.md](identity-and-access.md).

Related features: [Moderation](moderation.md), [Search](listing-search.md), [Geolocation](geolocation.md), [Saved searches](saved-searches.md), [Inquiries](inquiries.md), [Notifications](notifications.md), [Telegram publications](telegram-publications.md), [Rental confirmation](rental-confirmation.md), [Disputes](disputes.md), and [Reviews](reviews.md). Consult the applicable approved domain, data and integration architecture documents for implementation design.

Product exclusions are defined in the [main specification](../REQUIREMENTS.md). External Telegram integration design belongs to FR-PUB and the integration architecture.

This specification defines required listing behavior and acceptance scenarios based on approved decisions. Unresolved policies remain implementation gates only for the affected behavior. It does not assert implementation or verification of any functionality.

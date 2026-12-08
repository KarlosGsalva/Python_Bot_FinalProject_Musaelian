# Feature Specification — Moderation

**Project:** `Python_Bot_FinalProject_Musaelian`\
**Parent requirement:** FR-MOD\
**Related requirements:** FR-ID, FR-LST, FR-SRC, FR-SAV, FR-DSP, FR-REV, FR-NTF, FR-PUB; NFR-01–04, NFR-08; AC-02, AC-07, AC-08, AC-09, AC-11, AC-12, AC-13\
**Version:** 0.2\
**Date:** 2026-12-07\
**Status:** Requirements baseline reflecting owner-approved decisions; unresolved policies remain explicitly open.

## 1. Purpose and scope

Provide authorized pre-moderation of rental listings and all public review categories, and handle safety and privacy reports independently of ordinary disputes. Moderation protects public content eligibility, records attributable decisions and enables owners to correct rejected listings.

This specification owns content moderation, approval and rejection semantics, safety and privacy report handling, protective content measures, moderation authorization at the use-case boundary, and decision audit requirements. FR-ID owns administrative roles, account sanctions and preventive restrictions. The listing specification owns listing content and activation. The review specification owns review eligibility, editing, deletion, dispute-related visibility and aggregate-rating rules. The dispute specification owns rental-confirmation disputes and ordinary public review disputes, not content moderation or safety and privacy reports.

Use the terminology in [GLOSSARY.md](../GLOSSARY.md). The Marketplace Service owns moderation decisions and authoritative content state. Safety and privacy reporting belongs to the existing moderation context of the Marketplace Service. The Telegram Gateway provides user and administrative interaction; the Notification Service handles delivery. External publication and notification delivery do not decide whether content is approved or restricted.

## 2. Actors and permissions

| Actor | Responsibility and boundary |
|---|---|
| Listing owner | Submit their own listing, receive the decision and correct/resubmit rejected content. Cannot approve content solely by virtue of ownership. |
| Eligible review author | Submit their own public review under FR-REV and receive applicable moderation outcomes. Editing and resubmission follow the approved review policy. |
| Reporter | Submit a safety or privacy report and receive its outcome subject to confidentiality requirements. Suspended users retain restricted reporting access under FR-ID. |
| Reported user | Subject to review of reported conduct or content; has no automatic access to the reporter’s identity, contacts or evidence. |
| Moderator or supermoderator acting as an administrator | Inspect submissions and reports, decide cases or apply measures only with the explicit permission for the operation under ID-007. Dispute-resolution permission alone does not authorize content moderation. Resource authorization, privacy and owner-exclusive operations apply. |
| System worker | Process authorized downstream effects without inventing moderation decisions or impersonating a moderator. |

Common identity and permission requirements are defined in [identity-and-access.md](identity-and-access.md). ID-007 and ID-010 define bootstrap grants and protection of the sole supermoderator. Remaining ordinary moderator permission assignments and grant/revocation procedures are tracked in OQ-002. A rule governing moderators' decisions on their own content is a clarification candidate, not an approved exception or permission.

## 3. Detailed requirements and invariants

### MOD-001 — Submission and pre-moderation

The system shall make valid submitted listings and public reviews (listing reviews, owner reputation reviews and renter reputation reviews) available for review by authorized moderators. Submission shall not constitute approval or grant public visibility. Draft content and failed or unauthorized submissions shall not become public.

Validate listings under FR-LST and reviews under FR-REV before accepting submissions. Review eligibility is independent of content approval. An eligible renter who has personally confirmed completion may submit a listing review immediately, without awaiting mutual or timeout-based confirmation, subject to the approved eligibility and pre-moderation rules. Do not extend this eligibility rule to other review categories.

FR-REV limits access to private bot feedback to authorized administrators and its author, each within their permitted operations. It is not a public review and shall not enter the public-review publication workflow merely because it contains a rating or text.

### MOD-002 — Moderator access and decision authority

An authorized moderator shall be able to view pending submissions within their permission scope, inspect submitted content, and record approval or rejection. Return an explicit empty queue when there are no permitted pending submissions. Check authorization at queue access and again when deciding. A denied queue request must reveal neither content nor queue metadata.

A moderation action shall target a specific submission and the content reviewed by the moderator. An arbitrary listing or review identifier, a Telegram callback or access to an administrative menu shall not establish authority.

Unauthorized decisions shall have no moderation effect. Pending content and associated personal data shall be available only to actors authorized for the applicable purpose. Exact queue ordering, assignment and filtering are not specified as approved requirements.

### MOD-003 — Approval and publication eligibility

Approval shall apply to the content actually reviewed and shall not authorize changed content. An approval decision shall be recorded before any initial public publication of the approved content.

For listings, public discovery, public details, Telegram publication, saved-search eligibility and new inquiries shall satisfy LST-005: the listing exists, is active, has valid approval of its current public content, and has no applicable administrative restriction preventing public access or new inquiries. Approval alone shall not override unpublishing or restrictions. The exact initial activation and pending-state transition workflow remains open under OQ-005.

For public reviews, approval is necessary but does not replace the eligibility, deletion and dispute-related rules owned by FR-REV. Do not assume that approval always makes a review immediately visible. Bot feedback shall remain private.

### MOD-004 — Rejection and decision reasons

An authorized moderator shall be able to reject a pending submission. A rejected listing or review submission shall not authorize initial publication of its rejected content.

Listing rejection shall record a reason and inform the owner, as required by FR-MOD and AC-02. Preserve the reason and applicable decision information in the moderation history. The exact reason taxonomy, mandatory free-text details, validation limits and reason-disclosure policy remain open under OQ-005; review-specific reason requirements also require coordination with FR-REV and OQ-024. Do not invent a mandatory reason catalogue or disclose internal moderation notes indiscriminately.

A rejection of content shall not be treated as a finding of fraud, a rejection of rental completion or an administrative dispute decision. For an edited review with an existing published version, the visibility of that version remains governed by OQ-024; rejection of the edit does not by itself settle that policy.

### MOD-005 — Correction and resubmission

An authorized listing owner shall be able to correct rejected listing content and resubmit it for moderation, subject to the applicable validation requirements. A previous approval or rejection shall not automatically decide the new submission. Preserve attributable historical decisions.

The precise transitions for withdrawal, editing while pending, immediate versus explicit resubmission after material edits and republication of unapproved listings remain open under OQ-005. Whether and how a rejected review may be corrected and resubmitted shall be resolved with FR-REV under OQ-024. Do not assume a review-specific transition simply because it exists for listings.

### MOD-006 — Material edits and renewed moderation

Apply the definition of a material listing edit in LST-006. A successful material edit to approved public content shall require renewed moderation and remove public eligibility at commit, including public details and new inquiries, until all LST-005 conditions are satisfied again. Do not keep an older approved listing version publicly discoverable as a fallback. This also applies to approved but inactive listings when their public content changes.

Unpublishing alone does not require renewed moderation. An authorized administrator may unpublish within granted permissions. Owners retain edit and republication-request access. Republication requires valid approval of the current content, active status, and clearance of any applicable administrative restriction under LST-007 and LST-008. Editing does not remove a restriction. OQ-002 governs restriction removal authority. Permanent listing deletion is reserved for its owner under LST-011; neither moderator nor supermoderator privileges confer that authority.

Public review edits must not expose unapproved changed content. The review-specific moderation workflow, including whether a previous approved version remains visible while an edit awaits approval, remains open under OQ-024. Do not copy the listing fallback policy into the review lifecycle without an explicit decision.

### MOD-007 — Concurrent and repeated operations

Concurrent moderation, owner/author edits, submission withdrawals where supported, activation changes, protective restrictions and content deletion shall preserve the applicable public eligibility invariants. An approval of obsolete content shall not approve a newer version. Revalidate current authorization and submission/content state before committing a decision.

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

Rental-confirmation disputes, ordinary public review disputes and content moderation are distinct business operations. FR-DSP owns dispute eligibility, deadlines, appeal and resolution rules. A content approval shall not resolve a dispute or confirm rental completion. Opening a dispute shall not itself authorize submission or publication of a review.

Under FR-REV, an already published listing review affected by an open rental-confirmation dispute remains visible with an open-dispute indicator, subject to independent moderation and authorized deletion. Its score is excluded from the listing rating during that rental dispute. This rule shall not be replaced by a moderation rejection merely because a rental dispute exists. The policy for first publication during a rental dispute (OQ-021), and the treatment of an existing review after rejected confirmation or insufficient evidence (OQ-022), remain open in FR-REV/FR-DSP.

An ordinary public review dispute does not itself hide the disputed review or exclude its score from the applicable rating. Rating exclusion requires an authorized administrative decision on established grounds under FR-DSP and FR-REV. Authorized deletion of a review does not terminate an existing dispute against the respondent. Safety and privacy reports remain independent of dispute and appeal deadlines and do not renew ordinary dispute eligibility.

### MOD-011 — Safety and privacy report submission

Support safety and privacy reports about users, listings, public reviews and private in-bot messages independently of ordinary disputes. Reports may concern:

- Fraud or attempted fraud.
- Threats or blackmail.
- Harassment or abusive behavior.
- Unauthorized disclosure of personal data.
- Potentially illegal content or prohibited items.
- Impersonation.
- Spam or malicious links.

Reports shall remain possible regardless of the age of the reported content. Require a report category and reason; supporting evidence is optional. Validate submissions and apply duplicate detection and relevant rate limits. An unsuccessful report alone does not justify restricting legitimate new reports. Knowingly false reports may result in authorized sanctions under ID-010. Detailed abuse criteria, rate-limit thresholds and duplicate handling mechanics remain open; do not extend ordinary dispute quotas to this reporting mechanism.

Deleting reported content shall not terminate an existing report. Preserve the minimum historical context and evidence necessary for handling that report subject to applicable privacy and retention policies. Retained context shall not make deleted content publicly accessible or restorable. Users subject to account suspension retain restricted reporting access under ID-010; do not infer general access to other marketplace functions.

### MOD-012 — Report priority and administrative review

Assess the priority of valid reports and make them available only to authorized moderators. Apply the following initial administrative review targets:

| Priority | Risk examples | Initial review target |
|---|---|---|
| Critical | Credible threats, exposed sensitive personal data, ongoing dangerous activity | 4 hours |
| High | Suspected fraud, harassment, impersonation | 24 hours |
| Normal | Spam, offensive content and other non-urgent violations | 72 hours |

Prioritize according to the actual risk presented. These are operational targets for initial review, not guaranteed resolution deadlines, automatic decisions or automatic closure conditions. An overdue report remains eligible for review. The detailed priority assignment, queue ordering within a priority, escalation and operational measurement procedures remain to be specified.

Authorized moderators shall review relevant available information and evidence, determine whether a violation is established, and record an attributable decision and its reason. Review access and decision authority must be checked independently. The report decision and required audit and outgoing event intent follow MOD-007–009. Repeated or competing operations shall not duplicate sanctions or silently overwrite decisions.

### MOD-013 — Protective measures and sanctions

Submitting a report shall not automatically hide content, change ratings or impose administrative sanctions. Preventive rate limiting under ID-010 is a separate mechanism.

For urgent safety or privacy risks, an authorized moderator may temporarily hide affected public content before completing the investigation. Record the authorized actor, reason, affected content and time of the measure. A listing visibility restriction must immediately enforce LST-005, including public details and new inquiries, independently of Telegram synchronization. For public reviews, apply the protective visibility measure and coordinate rating contribution with FR-REV; the exact rating treatment during temporary protection remains open. Do not infer rating exclusion solely from report submission or ordinary review dispute submission.

For a temporarily hidden public review, effects on ordinary review-dispute filing eligibility, running deadlines and any public indicators remain open under OQ-043 and OQ-046. OQ-044 continues to govern rating treatment.

When a violation is established, authorized moderators may apply the permitted content measures: unpublish or restrict publication of a listing, or delete an offending public review if explicitly authorized. Apply applicable administrative sanctions under ID-010: warnings, temporary feature restrictions, temporary account suspension or permanent account suspension. Ordinary moderators cannot impose administrative restrictions or sanctions on the supermoderator. Apply the denial and state-preservation rules in ID-010. Automatic rate limits remain preventive. All actions require their corresponding authorization and must respect owner-exclusive operations and privacy requirements. No administrator may permanently delete another user's listing.

The exact sanction durations, scope of affected actions, permission assignments, restriction-lifting procedures, effects of account suspension on existing resources and sanction appeal procedure remain open under FR-ID. Do not implement automatic punitive escalation or infer automatic unpublishing of all listings on suspension. Temporary protective measures are not final findings of a violation.

### MOD-014 — Report confidentiality, notification and retention

Do not automatically disclose the reporter's identity, contact details or evidence to the reported user. Limit administrative access to information necessary for the authorized purpose. With explicit authorization under INQ-007 and INQ-010, an administrator may read the relevant reported private in-bot messages and necessary case context. Evidence access grants no reply authority. Apply the same privacy safeguards to queues, notifications, audit access, error responses and operational logs.

Audit administrative actions and access to sensitive evidence. Notify the reporter of the outcome without unnecessary disclosure of another user's private information. Notify other affected users as appropriate under the applicable moderation and sanction policies. Delivery follows FR-NTF; a delivery failure shall not invalidate a committed decision. Do not extend the dispute-decision email or phone fallback to safety reports without an approved notification policy.

Report and evidence retention, deletion/anonymization, detailed notification recipients and disclosure rules, and sanction appeal procedures remain open. Delivery of report outcomes to suspended users and any read-only access during suspension remain open under OQ-027 and OQ-045. Restricted safety-report submission under ID-010 remains available. No numerical retention periods or new evidence requirements are established by this specification.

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

### 4.3. Public review moderation

1. An eligible author submits a valid public review under FR-REV.
2. The submitted content remains nonpublic until approved and applicable publication conditions are met.
3. An authorized moderator inspects the submitted review and records a decision under MOD-002–004.
4. Apply the owning review eligibility, visibility and rating rules independently of the moderation decision, including the distinct treatment of rental-confirmation disputes and ordinary public review disputes under MOD-010.

Do not implement the unresolved edited-review, dispute-at-first-publication or post-dispute visibility paths on the basis of this workflow alone.

### 4.4. Safety and privacy report handling

1. The reporter selects a reportable object and category, supplies a reason, and optionally provides relevant evidence.
2. Validate the submission, apply preventive controls and detect duplicates. Preserve a valid report independently of the reported content's lifecycle.
3. Assess priority and make the report available for authorized administrative review under MOD-012.
4. If urgent safety or privacy risks warrant it, an authorized moderator may apply a temporary protective visibility measure under MOD-013.
5. Review the available information and determine whether a violation is established; record the decision and applicable authorized measures with the required audit and event intent.
6. Notify the reporter and other affected users as appropriate under MOD-014. Handle external delivery separately from the authoritative decision.

## 5. Conceptual decision and visibility conditions

These conditions are not a prescribed enum, database model or complete transition matrix.

| Condition | Consequence |
|---|---|
| Draft or not yet submitted | No initial public publication. |
| Pending initial moderation | No initial public publication. |
| Rejected submission | Rejected content is not approved for initial publication. |
| Approved current listing content | Public eligibility requires all LST-005 conditions. |
| Approved active listing with applicable protective restriction | Public details and new inquiries blocked immediately under LST-005. |
| Approved but inactive listing | Not publicly discoverable; approval does not override inactivity. |
| Materially edited approved listing | Nonpublic until all LST-005 conditions are satisfied again. |
| Approved public review | Apply FR-REV eligibility and publication rules; approval alone is insufficient. |
| Already published listing review affected by an open rental-confirmation dispute | Remains visible with a dispute indicator, subject to independent moderation and authorized deletion; rating excluded. |
| Ordinary public review dispute opened | No automatic visibility or rating change; rating exclusion requires an authorized decision on established grounds. |
| Safety or privacy report submitted | No automatic hiding, rating change or administrative sanction. |
| Authorized temporary protection of public content | Hide the affected content; apply LST-005 or FR-REV as relevant. |
| Reported content deleted | Existing report remains available for resolution, subject to retention and privacy policy. |
| Edited review awaiting moderation | Changed content cannot be exposed without approval; previous version visibility remains open (OQ-024). |

## 6. Acceptance criteria

The following scenarios define expected behavior for review and implementation. They are not executed tests. Resolve the referenced open decisions before implementing dependent cases.

| ID / references | Scenario | Expected result |
|---|---|---|
| AC-MOD-01 / MOD-001 | Submit a valid listing or eligible public review in each public review category | Available for authorized moderation; no initial public visibility before approval. |
| AC-MOD-02 / MOD-002 | Unauthorized user attempts to inspect a restricted submission or approve/reject it | Access/action denied; no unauthorized decision or content exposure. |
| AC-MOD-03 / MOD-003 | Approve current listing content, including an active listing under a protective restriction | Approval recorded; public eligibility only when all LST-005 conditions are met. Restrictions block public details, saved-search eligibility and new inquiries. |
| AC-MOD-04 / MOD-004,009 | Reject a listing with an applicable reason | Rejected content nonpublic; reason and attributable decision stored; owner notification intent durable. |
| AC-MOD-05 / MOD-005 | Owner corrects and resubmits a rejected listing | New content requires a new decision; previous decision remains attributable. |
| AC-MOD-06 / MOD-006 | Owner materially edits approved listing content | Public eligibility removed at commit, including public details and new inquiries; renewed approval required; no old-version fallback. |
| AC-MOD-07 / MOD-003,006 | Unpublish, or republish unchanged approved content | An unpublished listing is nonpublic. Unchanged content with valid approval can be republished without renewed moderation when no restriction remains. |
| AC-MOD-08 / MOD-007 | Moderator attempts to approve stale content after a concurrent edit | Newer unreviewed content is not approved or exposed. |
| AC-MOD-09 / MOD-007,008 | Retry a committed decision or race conflicting decisions | No duplicate business effect or silent overwrite; decision history remains attributable. |
| AC-MOD-10 / MOD-007,009 | Decision transaction fails, or notification/publication fails after commit | Failed transaction produces no committed success effect; committed decision remains authoritative and outgoing intent recoverable. |
| AC-MOD-11 / MOD-001,003,010 | Eligible renter submits after unilateral confirmation | Submission allowed subject to validation; no initial publication without approval and applicable review conditions. |
| AC-MOD-12 / MOD-003,010 | Open a rental-confirmation dispute affecting an already published listing review | Review remains visible with dispute indicator, subject to independent moderation and authorized deletion; rating excluded; no implicit moderation or dispute-resolution decision. |
| AC-MOD-13 / MOD-001,008 | Bot feedback is submitted or moderation history is accessed | Bot feedback remains private; audit and sensitive data are restricted to authorized actors. |
| AC-MOD-14 / MOD-002 | A moderator with queue permission opens a queue containing pending submissions | Return only pending submissions the moderator is permitted to see. |
| AC-MOD-15 / MOD-002 | A moderator with queue permission has no permitted pending submissions | Return an explicit empty queue. |
| AC-MOD-16 / MOD-002 | An actor without queue permission requests the queue | Deny access without disclosing content, existence, or counts. |
| AC-MOD-17 / MOD-010 | Open an ordinary public review dispute in each eligible public category | No automatic hiding or rating exclusion; an authorized decision on established grounds is required for exclusion. Review deletion does not terminate the dispute. |
| AC-MOD-18 / MOD-011 | Submit reports across approved categories and reportable objects, including old content and an expired ordinary dispute window | Valid reports accepted independently of ordinary dispute deadlines. Missing category or reason rejected; evidence is optional. |
| AC-MOD-19 / MOD-011 | Repeat a report or submit a legitimate new report after rejection | Apply duplicate detection and approved preventive limits without creating duplicate effects or treating prior rejection alone as grounds to prohibit reporting. |
| AC-MOD-20 / MOD-011 | Delete reported content while a report is open | Existing report remains available for resolution; retained historical context remains private and limited to applicable retention rules. |
| AC-MOD-21 / MOD-012 | Review critical, high and normal priority cases | Priorities reflect risk; initial review targets are 4, 24 and 72 hours respectively. Missing a target does not resolve or close a report. |
| AC-MOD-22 / MOD-012–014 | An unauthorized actor attempts to inspect report evidence, decide a report or apply a protective measure | Access and actions denied without unauthorized disclosure or business effects; authorized sensitive access and actions are attributable. |
| AC-MOD-23 / MOD-013 | Submit a report, then apply an authorized urgent protective restriction | Submission alone does not hide content, change ratings or impose sanctions. Authorized hiding takes effect in authoritative state; a restricted listing cannot be publicly accessed or receive new inquiries even if Telegram synchronization fails. |
| AC-MOD-24 / MOD-013 | An authorized moderator handles a confirmed violation. An actor without permission attempts a sanction, or an ordinary moderator attempts a restriction or sanction against the supermoderator. | Apply only permitted measures and sanctions under ID-010 with attributable reasons. Deny unauthorized attempts without changing the target's state. Owner-exclusive listing deletion remains prohibited to administrators, including the supermoderator. |
| AC-MOD-25 / MOD-011,014 | Suspended user submits a genuine safety or privacy report | Restricted reporting access remains available; normal marketplace access is not thereby restored. |
| AC-MOD-26 / MOD-014 | Notify the reporter or another affected user, including a delivery failure | The reporter receives the permitted outcome without unnecessary private data. Reporter identity, contacts and evidence are not automatically disclosed to the reported user. Failed delivery does not invalidate the decision. |
| AC-MOD-27 / MOD-012–014 | Retry report resolution or race competing administrative decisions | No duplicate sanctions or silent overwrite; committed decisions, required audit and outgoing event intent remain consistent. |

Use domain/application tests for decision and visibility invariants, authorization and repeated commands; PostgreSQL integration tests for competing decisions, stale approvals and atomic business/outbox persistence; and appropriate contract and Telegram flow checks after integrations exist. Coverage targets and verification procedure belong to engineering standards. Report actual test results only after execution.

## 7. Open decisions and dependencies

The central [OPEN_QUESTIONS.md](../OPEN_QUESTIONS.md) register owns tracking and resolution. These references do not create defaults.

- **OQ-005:** rejection reason requirements, withdrawals, pending edits, concurrent decisions, resubmission/activation transitions and invalidation of approval.
- **OQ-002, OQ-003:** administrative permission granularity and listing content validation.
- **OQ-021–024:** rental-dispute-related first publication and post-resolution visibility, remaining review deletion/recreation details and edited-review moderation policy. FR-REV owns review-specific eligibility and visibility.
- **OQ-010, OQ-027–029, OQ-039:** repeat alerts, notification and Telegram publication policies and capability verification.
- **OQ-020, OQ-030–031, OQ-037:** report evidence, abuse controls, retention/deletion and persistence/concurrency design.
- **OQ-043/OQ-044:** how temporary protective hiding interacts with ordinary review disputes and rating contribution under FR-DSP and FR-REV.
- **OQ-045:** sanction permissions, effects, lifting and appeals under ID-010.
- **OQ-046:** report triage, priority reassessment, escalation, report transitions, lifting protective measures and restricted reporting interaction. Outcome delivery remains under OQ-027.

MOD-011–014 establish the approved report mechanism, priority targets, protective measures and restricted reporting access for suspended users.

Additional clarification candidates remain: whether moderators may decide on their own content, whether ordinary moderation decisions can be revoked or appealed, and the details of queue assignment, ordering and escalation. These are not approved additional workflows. The already approved safety-report prioritization is not an open feature decision.

## 8. Related documents and exclusions

Core references: [REQUIREMENTS.md](../REQUIREMENTS.md), [GLOSSARY.md](../GLOSSARY.md), [OPEN_QUESTIONS.md](../OPEN_QUESTIONS.md), [identity-and-access.md](identity-and-access.md), and [listings.md](listings.md).

Related features: [Search](listing-search.md), [Saved searches](saved-searches.md), [Reviews](reviews.md), [Disputes](disputes.md), [Inquiries](inquiries.md), [Notifications](notifications.md), and [Telegram publications](telegram-publications.md). Apply the relevant approved domain model and engineering standards; detailed persistence and integration design belong to their architecture documents when established.

Out of scope for this specification: automatic content moderation or AI classifiers, moderator assignment automation, automatic punitive escalation, a separate reporting microservice, a prescribed database schema or ORM version field, RabbitMQ topology, Telegram callback implementation, administrative dispute outcomes, and a new public bot-feedback system. No implementation or runtime verification is asserted.

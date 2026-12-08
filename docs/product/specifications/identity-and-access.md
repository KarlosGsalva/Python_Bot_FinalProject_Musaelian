# Feature Specification — Identity and Access

**Project:** `Python_Bot_FinalProject_Musaelian`\
**Parent requirement:** FR-ID\
**Related requirements:** FR-MOD, FR-INQ, FR-DSP, FR-REV, FR-NTF; NFR-01, NFR-03, NFR-04, NFR-08; AC-01, AC-12, AC-13\
**Version:** 0.2\
**Date:** 2026-12-07\
**Status:** Reflects owner-approved identity and access policies and existing requirements. Explicitly open decisions and implementation proposals are not approved defaults.

## 1. Purpose and scope

Provide a trusted application identity for Telegram users, registration, profile management, required consent, role-aware navigation, authorization of protected operations, administrative roles and account restrictions. This specification owns identity and access behavior; individual feature specifications own their resource-specific eligibility and business rules.

Telegram is the initial user-facing interface. Both user and administrator interactions are in Russian. Internal HTTP and event interfaces are service interfaces, not public user login mechanisms.

## 2. Actors and terminology

Use the canonical terms in [GLOSSARY.md](../GLOSSARY.md).

- **Telegram user:** an actor identified from trusted Telegram context, who may not yet have completed application registration.
- **Registered user:** a Telegram user who has completed application registration, including the applicable acceptance requirements. Current acceptance, any additional purpose-specific consent, and operation-specific authorization are checked independently for protected actions.
- **Owner:** a registered user acting in relation to a listing they own.
- **Renter:** a registered user seeking rental or acting as the recorded renter of a particular rental confirmation.
- **Participant:** a recorded actor in a specific inquiry or rental confirmation.
- **Moderator (`MODERATOR`):** a user with explicitly assigned permissions for administrative operations.
- **Supermoderator (`SUPER_MODERATOR`):** the single privileged administrative role assigned exclusively to the project owner.
- **Restricted or suspended user:** an account subject to an applicable administrative restriction; suspension does not delete the account.
- **System worker:** a restricted service actor, not an end-user account or an administrator by default.

Owner and renter are contextual roles, not mutually exclusive global account types. Administrator denotes a moderator or supermoderator acting with the explicit permission for the operation. The term confers no additional role or permissions. Moderator permissions do not automatically imply dispute-resolution or private-feedback access. The ordinary registered-user role does not grant administrative permissions. Administrative permissions may be grouped into roles. Exact permission names, moderator role composition and grant/revocation procedures remain open under OQ-002.

## 3. Detailed requirements and invariants

The following requirements refine FR-ID and the related security and privacy requirements. Approved requirements are normative; details explicitly listed as open or proposed are not approved rules. This specification defines required behavior, not verified implementation.

### ID-001 — Trusted identity

The system shall identify the acting user from trusted Telegram context. User-supplied identifiers, usernames, callback payloads and resource identifiers shall not independently establish the actor's identity or administrative authority.

The internal service boundary shall preserve trustworthy actor information and reject unauthorized service access. The exact identity propagation and service-authentication contract is owned by `docs/architecture/INTEGRATION_CONTRACTS.md` (OQ-034).

### ID-002 — Registration and entry

The `/start` entry point shall support registration and required consent before access to operations requiring them. Registration shall associate the application identity with the trusted Telegram identity and validate the applicable registration data.

Registration shall use the trusted Telegram user ID and collect only necessary profile information. Record acceptance of terms and acknowledgment of privacy notices under ID-004. Phone number and email address are optional during the MVP; users shall be able to register and use eligible marketplace functionality without either contact detail.

Searching listings, viewing listing details and reading public reviews inside the bot shall require completed application registration and applicable terms acceptance and privacy notice acknowledgment. Apply the operation-specific authorization rules under ID-006. Readers may view public Telegram channel content without application registration, subject to Telegram channel access. Channel deep links into the bot follow PUB-006 and the entry workflow in section 4.1.

Returning users shall be recognized without creating an additional identity merely because they repeat `/start`. The exact necessary profile fields, field validation details and other pre-registration actions outside the approved access policy remain open under OQ-001.

### ID-003 — Profile management

Registered users shall be able to manage their own permitted profile information. Changes shall be validated and authorized against the authenticated actor. Profile data shall not be publicly disclosed solely because it exists in the system.

Keep optional phone numbers and email addresses private by default. Providing a contact detail for service communication does not authorize disclosure to other marketplace users. Require separate explicit consent for direct contact disclosure under ID-004 and the contact policy in FR-INQ. Optional contact details authorized for communication may be used for dispute-decision notification fallback under FR-NTF; this does not authorize public disclosure or alternative login.

Editable fields, contact validation, update and verification details remain open under OQ-001 and OQ-012. Mandatory phone collection, phone verification and phone-based account recovery are deferred to post-MVP evaluation. No automated SMS or email infrastructure is prescribed by this specification.

### ID-004 — Required consent

The system shall collect and record required consent or acceptance for the applicable purpose before performing an operation that requires it. Consent for one purpose shall not automatically be treated as authorization for an unrelated disclosure.

Record acceptance of terms and acknowledgment of privacy notices during registration. Require separate explicit consent before direct contact disclosure. Registration and ordinary eligible marketplace access shall not depend on providing a phone number or email address or consenting to their disclosure.

Consent is distinct from authentication and resource authorization. Exact notice/terms versions, recording fields, renewed acceptance requirements and withdrawal effects remain open under OQ-001 and OQ-012. Retention and deletion effects are governed by OQ-031.

### ID-005 — Role-aware navigation

The bot shall present Russian-language navigation appropriate to the user's registration, applicable consent and permissions. Registered users may use both owner and renter workflows when eligible. Administrative actions shall be offered only to users authorized for them. Navigation shall reflect applicable account and feature restrictions under ID-010, including restricted safety and privacy reporting access for suspended users.

UI visibility is not a security boundary. Every protected operation shall independently enforce authorization even when invoked using a stale or manually constructed callback, command or internal request.

### ID-006 — Resource authorization

Application use cases shall enforce the actor's permission to perform an action on its target resource. Resource identifiers are not proof of ownership or participation. Authorization shall be checked using authoritative resource and permission information.

The system shall prevent unauthorized reads and mutations of private records. The feature specification owning a resource defines its precise business prerequisites and authorized actor relationships. Identity and access provides the common identity and permission policy. Apply current restrictions under ID-010 as well as resource-specific eligibility. Administrative permissions do not override domain invariants, privacy requirements or operations reserved for the resource owner.

### ID-007 — Administrative access

Administrative and moderation actions shall require explicitly granted permissions appropriate to the operation. Ownership of a listing, an administrator menu or possession of a target identifier shall not grant such permissions.

Use explicit administrative permissions that can be grouped into roles. A moderator shall operate only within their assigned permissions and shall not elevate their own privileges.

The system shall support exactly one supermoderator, assigned exclusively to the project owner through controlled bootstrap bound to the project owner's trusted Telegram user ID. Bootstrap shall grant that actor all defined administrative permissions, including moderator permission management. Do not provide application-level mechanisms to appoint additional supermoderators, replace the supermoderator, transfer the role or elevate another moderator to it. Registration, profile updates and user-supplied identity data shall not grant administrative privileges.

Deny ordinary moderator attempts to revoke the supermoderator's role or any of their administrative permissions. Leave the target's role and permissions unchanged. Apply ID-010 to restrictions and sanctions targeting the supermoderator. Every supermoderator operation still requires its applicable explicit permission and remains subject to resource authorization, domain invariants, privacy requirements, owner-exclusive operations and applicable automatic preventive controls.

After a Telegram failure that qualifies for manual dispute-decision fallback under DSP-014 and NTF-010, an administrator with explicit permission for the operation shall use the audited Marketplace workflow. The workflow shall revalidate the selected contact and communication authorization before each manual attempt. Limit access to the recipient's voluntarily provided email address or phone number needed to communicate that decision. Keep the contact private from other participants. Audit contact access and the manual attempt, and record its outcome and available permitted evidence. Use Telegram exclusively if no communication-authorized alternative is available.

Administrative access to private conversations, dispute evidence, safety/privacy reports and bot feedback shall be restricted to the authorized purpose and scope defined by the owning feature. Administrative reads of private in-bot messages require explicit authorization for a dispute or safety/privacy report investigation under INQ-007, INQ-010 and MOD-014. This access covers relevant evidence and necessary case context only and grants no reply authority. Protect reporter identity and evidence in accordance with FR-MOD. Security-sensitive and administrative decisions, including applicable permission changes, shall be attributable in the business audit record. OQ-002 tracks remaining moderator assignment, grant/revocation procedures, revocation consistency and operation-specific permission granularity. No moderator permission follows automatically from the role name.

### ID-008 — Service access

System workers and internal service callers shall operate with restricted service permissions. Service identity shall not automatically confer unrestricted user or administrator authority. Operations performed on behalf of a user shall preserve the actor relationship required by the owning use case.

The integration authentication mechanism and the exact permission mapping remain architectural decisions under OQ-034.

### ID-009 — Input validation, privacy and abuse prevention

Registration, profile changes and protected operations shall validate external input, apply relevant abuse controls and protect credentials and personal information. Validation shall not replace authorization. Logs shall not expose secrets or sensitive user content.

Cross-cutting controls are owned by `docs/engineering/SECURITY_STANDARDS.md` and, when available, `docs/engineering/LOGGING_STANDARDS.md`. Rate-limit thresholds and behavior on backend failure remain open under OQ-030; retention and account-removal rules remain open under OQ-031.

### ID-010 — Sanctions and preventive restrictions

The MVP shall support administrative warnings, automatic rate limits, temporary feature restrictions, temporary account suspension and permanent account suspension. Automatic rate limits are preventive controls distinct from administrative sanctions. The system shall enforce applicable restrictions in application use cases, not only in Telegram navigation.

Administrative sanctions require the corresponding authorization and attributable administrative decisions. Suspension shall not be treated as account deletion. Users subject to suspension shall retain a restricted mechanism for reporting genuine safety and privacy violations under FR-MOD. Reporting alone shall not automatically impose sanctions or hide content. Do not introduce penalty points, violation scoring or automatic sanction escalation in the MVP.

Deny any ordinary moderator attempt to impose an administrative restriction or sanction on the supermoderator and leave the target's restriction and sanction state unchanged. This protection applies even when the ordinary moderator has the permission for that operation. Enforce applicable automatic preventive controls, including rate limits, for the supermoderator.

The detailed abuse criteria, sanction durations, scope of affected actions, moderator permissions for imposing or lifting sanctions on permitted targets, sanction appeals, and effects on existing listings, conversations and other ordinary marketplace operations remain open under OQ-030 and OQ-045. Preserve existing dispute records and apply their approved lifecycle and privacy rules; suspension does not itself resolve a dispute. Access to dispute or appeal actions and any read-only access to report outcomes and dispute decisions during suspension remain open under OQ-045. Delivery of those outcomes and decisions during suspension remains open under OQ-027. Rate-limit thresholds and backend-failure behavior remain open under OQ-030. Account removal and data-retention consequences remain governed by OQ-031.

## 4. Business workflows

### 4.1. Entry and registration

1. The actor invokes `/start` through Telegram or opens the bot through a channel deep link.
2. The system obtains trusted actor identity and determines the existing registration and consent state.
3. If registration or applicable consent is incomplete, the bot guides the actor through the required steps.
4. The system validates and records the required data and acceptance according to ID-002 and ID-004; optional contact details may be omitted.
5. Once the relevant prerequisites are satisfied, the bot provides role-appropriate navigation reflecting applicable restrictions. For a channel link, revalidate current LST-005 eligibility and applicable authorization before returning the requested listing details under PUB-006.

For a returning user, reuse the existing identity, re-evaluate applicable prerequisites and show the appropriate navigation. Do not assume that a previous successful entry permanently grants access.

The exact screens, field order and optional navigation are not fixed by this workflow.

### 4.2. Profile update

1. The registered user requests a permitted profile change.
2. The application checks actor identity, target ownership and applicable permissions and consent.
3. The proposed data is validated.
4. A successful change is persisted; an invalid or unauthorized request does not modify the profile.
5. The bot reports the result in Russian without exposing unrelated private information.

### 4.3. Protected operation

1. Resolve the trusted actor and target resource.
2. Check the applicable registration and consent prerequisites, actor permission, resource relationship, current restrictions and feature-specific conditions. Apply the target protections in ID-007 and ID-010 to administrative operations.
3. Reject the operation if a prerequisite fails; otherwise execute the use case within its required consistency boundary.
4. Record an attributable audit entry when required and return an appropriate response.

The workflow describes required checks, not a mandatory evaluation order, middleware structure or class design. The exact resource-existence disclosure and error contract must be specified consistently with the security and integration contracts.

### 4.4. Controlled supermoderator bootstrap

Bind the sole supermoderator to the project owner's trusted Telegram user ID and explicitly grant that identity all defined administrative permissions under ID-007. Subsequent requests use the same permission, resource, privacy and preventive checks as other protected operations. Bootstrap mechanics remain open under OQ-034 and OQ-041.

## 5. Permission boundaries by feature

This is a navigation aid, not an exhaustive role-permission matrix or a replacement for the owning feature specification. Administrative operations require their applicable explicit permissions, including when performed by the supermoderator. The exact mapping of moderator permissions remains open.

| Operation | Relevant actor / authorization condition | Owning feature |
|---|---|---|
| Maintain profile | Registered user acting on their own permitted profile | FR-ID / this document |
| Create or edit listing | Registered owner; existing listing must belong to actor for owner mutations | FR-LST / `listings.md` |
| Unpublish listing | Listing owner or explicitly authorized administrator | FR-LST / `listings.md` |
| Permanently delete listing | Listing owner only; administrative unpublishing authority does not grant hard-deletion rights | FR-LST / `listings.md` |
| Approve or reject a submission | Explicitly authorized moderator | FR-MOD / `moderation.md` |
| Search listings or view public listing details in the bot | Registered user with applicable terms and privacy acceptance and current authorization. Listing eligibility follows LST-005 and search results must match the criteria | FR-SRC / SRC-001, SRC-007 and FR-PUB / PUB-006 |
| Read public reviews in the bot | Registered user with applicable terms and privacy acceptance and current authorization | FR-REV / REV-011 |
| Manage saved search | Authorized user acting on their own saved search | FR-SAV / `saved-searches.md` |
| Disclose permitted direct contact | Eligible renter requesting contact for a listing satisfying LST-005. Disclosure requires separate explicit consent | FR-INQ / INQ-001–002 |
| Submit private in-bot inquiry | Eligible renter contacting the owner of a listing satisfying LST-005, subject to inquiry eligibility and applicable consent. Direct-contact disclosure consent is not required | FR-INQ / INQ-002–003 |
| Read or reply as an inquiry participant | Authorized recorded participant acting under the applicable conversation access policy | FR-INQ / INQ-004–005 |
| Read private in-bot message evidence | Administrator with explicit authorization for a dispute or safety/privacy report investigation. Limit access to relevant messages and necessary case context, with attributable audit and no reply authority | FR-INQ / INQ-007, INQ-010 and FR-MOD / MOD-014 |
| Confirm rental completion | Specifically recorded rental participant | FR-RNT / `rental-confirmation.md` |
| Open rental-confirmation dispute | Eligible recorded rental participant within the applicable window | FR-DSP / `disputes.md` |
| Open or appeal public review dispute | Eligible affected party under the review-dispute policy | FR-DSP / `disputes.md` |
| Resolve dispute | Administrator with applicable dispute-resolution permission | FR-DSP / `disputes.md` |
| Perform manual dispute-decision notification fallback | Administrator with explicit permission for the operation. After a qualifying failure, use only the revalidated, communication-authorized contact needed for the decision. Audit contact access and the manual attempt and record the outcome and available permitted evidence | FR-ID / ID-007, FR-DSP / DSP-014 and FR-NTF / NTF-010 |
| Submit listing review | Eligible renter; no self-review | FR-REV / `reviews.md` |
| Submit owner or renter reputation review | Eligible author under the respective review policy; no self-review | FR-REV / `reviews.md` |
| Submit private bot feedback | Eligible registered user | FR-REV / `reviews.md` |
| Edit review or bot feedback | Author only, subject to the applicable category policy | FR-REV / `reviews.md` |
| Delete review or bot feedback | Author or administrator with explicit deletion permission for the applicable category | FR-REV / `reviews.md` |
| Access private bot feedback | Author or explicitly authorized administrator, within their permitted operations | FR-REV / `reviews.md` |
| Submit safety or privacy report | Eligible reporter; restricted reporting mechanism available to suspended users | FR-MOD / `moderation.md` |
| Access evidence, review reports or apply protective measures | Administrator with applicable permissions and a necessary authorized purpose | FR-MOD / `moderation.md` |
| Impose or lift administrative restriction or sanction | Administrator with the applicable explicit permission. Ordinary moderators cannot impose restrictions or sanctions on the supermoderator. Remaining sanction authority is tracked in OQ-045 | FR-ID / ID-010 |
| Assign or revoke ordinary moderator permissions | Explicit moderator permission management authority granted to the supermoderator at bootstrap. Remaining assignments and procedures are tracked in OQ-002. Self-elevation and ordinary-moderator revocation of the supermoderator's role or permissions are prohibited | FR-ID / ID-007 |
| Execute delivery work | Restricted service actor acting within the delivery contract | FR-NTF / `notifications.md` |

The accepted rule allowing a renter to submit a review immediately after their own rental confirmation does not bypass registration, authorization or review moderation. The exact review eligibility policy belongs in FR-REV, not here.

## 6. Validation, repeated operations and failures

- Missing or untrusted actor identity shall not result in access to a protected operation.
- Invalid profile or registration input shall not create a valid registered state or overwrite valid data.
- Repeated requests shall preserve identity uniqueness and must not create duplicate business effects where the operation is idempotent under NFR-01.
- An unauthorized operation shall not modify the target or disclose its private contents.
- A stale Telegram menu or callback shall not override current authorization or applicable restrictions.
- Omission of optional phone number or email address shall not cause registration to fail.
- A public registration, profile update or administrative request shall not create a second supermoderator or transfer or replace the existing supermoderator.
- A failure to persist required registration or consent data shall not be represented as successful completion.
- Infrastructure and authorization failures shall not expose internal exception details, credentials or sensitive personal data through the bot.

### Implementation-facing proposals (not approved defaults)

These are recommended refinements for owner review, not approved technical design or additional product features:

- Enforce one logical application identity per trusted Telegram user ID with a persistence uniqueness guarantee; concurrent first-entry attempts should converge without creating multiple identities.
- Evaluate effective privileges against current authoritative state rather than treating old UI state or long-lived claims as permanently valid. The precise revocation consistency and in-flight request policy belongs to OQ-002 and OQ-034.
- Keep registration progress, consent evidence and administrative permissions conceptually distinct rather than using a single overloaded role or account-status field.

No implementation enum, ORM table, token format, caching strategy or permission storage model is prescribed here. The approved administrative role names describe product behavior, not a required code representation.

## 7. Acceptance criteria

These scenarios refine AC-01 and AC-13 and support AC-12 through restricted safety/privacy reporting access and applicable authorization. They are acceptance scenarios, not executed tests. Scenarios that depend on open decisions cannot be considered fully specified until those decisions are approved.

| ID | Scenario | Expected result |
|---|---|---|
| AC-ID-01 / ID-001 | An actor supplies another user's identifier as input while acting through their own trusted context. | The supplied identifier does not change the acting identity or grant access to the other user's private records. |
| AC-ID-02 / ID-002, ID-004, ID-006 | A new Telegram user invokes `/start`, attempts to search listings, view listing details or read public reviews in the bot before registration or required acceptance is complete, then completes both without a phone number or email address. | Trusted Telegram identity alone gives no access to these operations. After completion, a valid registered identity and role-appropriate navigation are available. Each operation still enforces current authorization. Exact necessary profile inputs and steps remain open under OQ-001. |
| AC-ID-03 / ID-002 | The same registered user invokes `/start` again. | The existing identity is recognized; no duplicate identity is created. |
| AC-ID-04 / ID-003 | A user attempts to modify another user's profile or submits invalid profile data. | The operation is rejected; the target profile remains unchanged. |
| AC-ID-05 / ID-004 | A user attempts an operation requiring consent that has not been provided. | The protected operation is not performed. Exact consent lifecycle details remain open under OQ-001 and OQ-012. |
| AC-ID-06 / ID-005 | A registered user acts as owner of one listing and renter for another. | Both eligible workflows are available without requiring mutually exclusive global roles. |
| AC-ID-07 / ID-005, ID-006 | A user invokes a forged or stale callback to mutate a listing belonging to another user. | The application denies the operation; no unauthorized change occurs. |
| AC-ID-08 / ID-007 | An actor without the corresponding administrative permission attempts to approve a listing, resolve a dispute or read another user's private bot feedback. | Access is denied for each operation. Exact moderator permission mapping remains open under OQ-002. |
| AC-ID-09 / ID-007 | An authorized administrator performs an applicable auditable decision. | The decision is attributable to the actor and retains the required reason/time according to the owning feature. |
| AC-ID-10 / ID-008 | An unauthorized internal caller attempts a protected operation. | The call is rejected; service access does not bypass authorization. Mechanism pending OQ-034. |
| AC-ID-11 / ID-009 | Invalid input or a failed operation occurs during registration or profile management. | Russian-language failure feedback is safe, and logs do not disclose secrets or sensitive content. |
| AC-ID-12 / ID-003, ID-004 | A registered user provides an optional contact detail for communication but has not consented to direct disclosure. | The detail remains private. Direct disclosure requires separate consent. Withholding disclosure consent leaves registration valid and ordinary eligible listing search, listing details and public review reads available. |
| AC-ID-13 / ID-007 | Controlled bootstrap provisions the project owner's trusted Telegram identity as supermoderator. The supermoderator exercises moderator permission management under the applicable policy. Another user attempts to obtain, replace or transfer the role through application operations. | Only the project owner's identity holds the role and receives all defined administrative permissions at bootstrap. Management operations follow their permission and resource rules. Additional appointment, replacement, transfer and elevation are unavailable. |
| AC-ID-14 / ID-006, ID-007 | A moderator attempts an operation outside their granted permissions or attempts self-elevation. An administrator, including the supermoderator, attempts to hard-delete another user's listing. The supermoderator requests a private record outside the authorized purpose. | Deny the operations without changing the target or disclosing private data. The supermoderator remains subject to explicit permissions, resource and privacy rules, domain invariants and owner-exclusive operations. |
| AC-ID-15 / ID-010 | Exercise the five approved sanction and restriction types through authorized workflows and automatic rate limiting, including an applicable rate limit reached by the supermoderator. | Applicable restrictions are enforced. Rate limiting applies independently as a preventive control. Sanctions are attributable, and suspension does not delete the account. Exact sanction scope, durations, permissions and thresholds remain subject to the open policies. |
| AC-ID-16 / ID-005, ID-010 | A suspended user accesses the restricted safety/privacy reporting mechanism. | The user can submit an eligible report under FR-MOD without restoring ordinary marketplace access. |
| AC-ID-17 / ID-003, ID-004, ID-007, DSP-014, NTF-010 | Telegram delivery of a dispute decision meets the fallback failure policy. Compare recipients with and without an authorized alternative contact and an administrator without the applicable permission. | Only an explicitly authorized administrator may revalidate and access the communication-authorized contact for the linked decision. Audit contact access and the manual attempt and record the outcome and available permitted evidence. Without an authorized alternative, Telegram remains exclusive. No contact data is disclosed to other participants or to the unauthorized actor. |
| AC-ID-18 / ID-006, ID-007 | A review author, authorized administrator and unrelated user attempt review edits, deletion and access to private bot feedback. | Only authors may edit; deletion and private feedback access follow the applicable explicit author/administrator permissions under FR-REV. |
| AC-ID-19 / ID-007, ID-010 | An ordinary moderator attempts to revoke the sole supermoderator's role or permissions, or impose a restriction or sanction even though the moderator holds the corresponding operation permission. | Deny each request and preserve the target's role, permissions, restrictions and sanctions. Applicable automatic preventive controls remain in force. |

Concurrent first-registration tests and permission-revocation tests should be added when the corresponding refinements and policies are approved. The testing strategy and exact integration tests belong in engineering documentation and bounded implementation tasks.

## 8. Open decisions and implementation gates

The authoritative unresolved-question register is [OPEN_QUESTIONS.md](../OPEN_QUESTIONS.md). These references do not close or change its entries.

| Reference | Required decision | Affected scope |
|---|---|---|
| OQ-001 | Exact necessary profile fields, validation, other pre-registration actions, profile synchronization, terms/privacy versions, recording and withdrawal effects. ID-002 establishes the registration requirement for in-bot listing search, listing details and public review reads | Registration, profile validation, consent-dependent access |
| OQ-002 | Ordinary moderator assignments, grant/revocation procedures, revocation consistency and operation-specific permission granularity | Administrative authorization and management under ID-007 |
| OQ-012 | Remaining contact fields, disclosure/withdrawal details and inquiry access rules; separate disclosure consent already required | Contact-related profile data and publication |
| OQ-027 | Remaining notification and fallback policy under FR-NTF, including delivery of report outcomes and dispute decisions during suspension | Manual fallback under ID-007 and suspension under ID-010 |
| OQ-030 | Abuse-control thresholds and policy when the rate-limit backend is unavailable | Abuse controls |
| OQ-031 | Retention, deletion/anonymization and account removal consequences | Identity and consent lifecycle |
| OQ-034 / OQ-041 | Internal identity propagation, service authentication, error contracts and controlled bootstrap integration and deployment mechanics | Service integration and deployment |
| OQ-045 | Sanction permissions for permitted targets, duration, effects, lifting, appeals and access to dispute/appeal operations during suspension | Sanction lifecycle under ID-010 |
| OQ-046 | Interaction details for the approved restricted safety/privacy reporting mechanism for suspended users | Navigation and reporting access under ID-005, ID-010 and FR-MOD |

Telegram profile synchronization and revocation behavior for in-flight operations remain to be specified. The approved bootstrap grants and protection of the sole supermoderator are defined in ID-007 and ID-010.

Post-MVP evaluation covers mandatory phone collection, phone verification and phone-based account recovery. Manual dispute-decision fallback using voluntarily provided and communication-authorized contact details is in scope. FR-NTF and FR-DSP govern channel priority and the unresolved effects of undeliverable decisions on appeal timing.

Only implementation work that depends on unresolved answers is blocked. Approved, independent identity/access behavior may be implemented through bounded core-first tasks.

## 9. Related documents and exclusions

Related product requirements and canonical terminology:

- [REQUIREMENTS.md](../REQUIREMENTS.md): FR-ID, NFR-01, NFR-03, NFR-04, NFR-08; AC-01 and AC-13 (primary), AC-12 (supporting), and related functional requirements.
- [GLOSSARY.md](../GLOSSARY.md): canonical domain terminology.
- [OPEN_QUESTIONS.md](../OPEN_QUESTIONS.md): unresolved decisions.

Related feature specifications are identified in section 5. Architecture and engineering documents govern the relevant design, contracts, security and testing practices; consult their applicable approved content. This specification does not depend on private agent or development-process documents.

The specification does not define database schemas, HTTP endpoint paths, service token formats, Telegram FSM state names, login/password or alternative identity providers, a general-purpose identity administration platform, automated fallback delivery infrastructure, supermoderator appointment/replacement/transfer workflows, or account deletion behavior not yet agreed. Identity and access remains within the Marketplace Service in the accepted initial service boundaries; the Telegram Gateway adapts trusted Telegram input and does not own the business identity database.

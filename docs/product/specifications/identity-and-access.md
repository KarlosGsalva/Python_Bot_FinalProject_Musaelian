# Feature Specification — Identity and Access

**Project:** `Python_Bot_FinalProject_Musaelian`  
**Intended path:** `docs/product/specifications/identity-and-access.md`  
**Parent requirement:** FR-ID  
**Related requirements:** NFR-01, NFR-03, NFR-04, NFR-08; AC-01  
**Version:** 0.1  
**Date:** 2026-11-27  
**Status:** Draft for owner approval; unresolved policies are not authorized implementation defaults.

## 1. Purpose and scope

Provide a trusted application identity for Telegram users, registration, profile management, required consent, role-aware navigation and authorization of protected operations. This specification owns identity and access behavior; individual feature specifications own their resource-specific eligibility and business rules.

Telegram is the initial user-facing interface. Both user and administrator interactions are in Russian. Internal HTTP and event interfaces are service interfaces, not public user login mechanisms.

## 2. Actors and terminology

Use the canonical terms in [GLOSSARY.md](../GLOSSARY.md).

- **Telegram user:** an actor identified from trusted Telegram context, who may not yet have completed application registration.
- **Registered user:** a user who has completed the applicable registration requirements; consent and authorization are checked independently for protected actions.
- **Owner:** a registered user acting in relation to a listing they own.
- **Renter:** a registered user seeking rental or acting as the recorded renter of a particular rental confirmation.
- **Participant:** a recorded actor in a specific inquiry or rental confirmation.
- **Administrator / Moderator:** a user with explicitly granted permissions for the relevant administrative operation.
- **System worker:** a restricted service actor, not an end-user account or an administrator by default.

Owner and renter are contextual roles, not mutually exclusive global account types. Moderator permissions do not automatically imply dispute-resolution or private-feedback access. Exact permission names, grant/revocation procedures and role composition remain open under OQ-002.

## 3. Detailed requirements and invariants

The following requirements refine FR-ID and the related security and privacy requirements. They are draft normative text reflecting the existing project direction; details explicitly listed as open or proposed are not approved rules.

### ID-001 — Trusted identity

The system shall identify the acting user from trusted Telegram context. User-supplied identifiers, usernames, callback payloads and resource identifiers shall not independently establish the actor's identity or administrative authority.

The internal service boundary shall preserve trustworthy actor information and reject unauthorized service access. The exact identity propagation and service-authentication contract is owned by `docs/architecture/INTEGRATION_CONTRACTS.md` (planned; OQ-034).

### ID-002 — Registration and entry

The `/start` entry point shall support registration and required consent before access to operations requiring them. Registration shall associate the application identity with the trusted Telegram identity and validate the applicable registration data.

Returning users shall be recognized without creating an additional identity merely because they repeat `/start`. The exact registration fields, consent requirements and permitted pre-registration actions remain open under OQ-001.

### ID-003 — Profile management

Registered users shall be able to manage their own permitted profile information. Changes shall be validated and authorized against the authenticated actor. Profile data shall not be publicly disclosed solely because it exists in the system.

Contact disclosure follows FR-INQ and its feature-specific consent policy. Editable fields, field constraints and any additional verification requirements remain open under OQ-001 and OQ-012.

### ID-004 — Required consent

The system shall collect and record required consent or acceptance for the applicable purpose before performing an operation that requires it. Consent for one purpose shall not automatically be treated as authorization for an unrelated disclosure.

Consent is distinct from authentication and resource authorization. The precise required consent types, versioning and recording fields, renewed acceptance requirements and withdrawal effects remain open under OQ-001. Retention and deletion effects are governed by OQ-031.

### ID-005 — Role-aware navigation

The bot shall present Russian-language navigation appropriate to the user's registration, applicable consent and permissions. Registered users may use both owner and renter workflows when eligible. Administrative actions shall be offered only to users authorized for them.

UI visibility is not a security boundary. Every protected operation shall independently enforce authorization even when invoked using a stale or manually constructed callback, command or internal request.

### ID-006 — Resource authorization

Application use cases shall enforce the actor's permission to perform an action on its target resource. Resource identifiers are not proof of ownership or participation. Authorization shall be checked using authoritative resource and permission information.

The system shall prevent unauthorized reads and mutations of private records. The feature specification owning a resource defines its precise business prerequisites and authorized actor relationships. Identity and access provides the common identity and permission policy.

### ID-007 — Administrative access

Administrative and moderation actions shall require explicitly granted permissions appropriate to the operation. Ownership of a listing, an administrator menu or possession of a target identifier shall not grant such permissions.

Administrative access to private conversations, dispute evidence and bot feedback shall be restricted to the authorized purpose and scope defined by the owning feature. Security-sensitive and administrative decisions shall be attributable in the business audit record. Exact administrative permission granularity and management remain open under OQ-002.

### ID-008 — Service access

System workers and internal service callers shall operate with restricted service permissions. Service identity shall not automatically confer unrestricted user or administrator authority. Operations performed on behalf of a user shall preserve the actor relationship required by the owning use case.

The integration authentication mechanism and the exact permission mapping remain architectural decisions under OQ-034.

### ID-009 — Input validation, privacy and abuse prevention

Registration, profile changes and protected operations shall validate external input, apply relevant abuse controls and protect credentials and personal information. Validation shall not replace authorization. Logs shall not expose secrets or sensitive user content.

Cross-cutting controls are owned by `docs/engineering/SECURITY_STANDARDS.md` and `LOGGING_STANDARDS.md` (planned). Rate-limit thresholds and behavior on backend failure remain open under OQ-030; retention and account-removal rules remain open under OQ-031.

## 4. Business workflows

### 4.1. Entry and registration

1. The actor invokes `/start` through Telegram.
2. The system obtains trusted actor identity and determines the existing registration and consent state.
3. If registration or applicable consent is incomplete, the bot guides the actor through the required steps.
4. The system validates and records the required data and acceptance according to the approved policy.
5. Once the relevant prerequisites are satisfied, the bot provides role-appropriate navigation.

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
2. Check the applicable registration and consent prerequisites, actor permission, resource relationship and feature-specific conditions.
3. Reject the operation if a prerequisite fails; otherwise execute the use case within its required consistency boundary.
4. Record an attributable audit entry when required and return an appropriate response.

The workflow describes required checks, not a mandatory evaluation order, middleware structure or class design. The exact resource-existence disclosure and error contract must be specified consistently with the security and integration contracts.

## 5. Permission boundaries by feature

This is a navigation aid, not an exhaustive role-permission matrix or a replacement for the owning feature specification. All listed feature documents are planned unless already present in the repository.

| Operation | Relevant actor / authorization condition | Owning feature |
|---|---|---|
| Maintain profile | Registered user acting on their own permitted profile | FR-ID / this document |
| Create or manage listing | Registered owner; existing listing must belong to actor for owner mutations | FR-LST / `listings.md` |
| Approve or reject a submission | Explicitly authorized moderator | FR-MOD / `moderation.md` |
| Discover public listings | Registered user; only approved active listings are discoverable | FR-SRC / `listing-search.md` |
| Manage saved search | Authorized user acting on their own saved search | FR-SAV / `saved-searches.md` |
| Contact owner or submit inquiry | Eligible renter; contact consent and listing eligibility apply | FR-INQ / `inquiries.md` |
| Read or reply to private inquiry | Recorded participant; authorized administrative dispute access only as specified | FR-INQ / `inquiries.md` |
| Confirm rental completion | Specifically recorded rental participant | FR-RNT / `rental-confirmation.md` |
| Open or resolve dispute | Recorded participant to open; authorized administrator to resolve | FR-DSP / `disputes.md` |
| Submit listing review | Eligible renter; no self-review | FR-REV / `reviews.md` |
| Edit or delete review | Review author, subject to applicable review policy | FR-REV / `reviews.md` |
| Access private bot feedback | Explicitly authorized administrator | FR-REV / `reviews.md` |
| Execute delivery work | Restricted service actor acting within the delivery contract | FR-NTF / `notifications.md` |

The accepted rule allowing a renter to submit a review immediately after their own rental confirmation does not bypass registration, authorization or review moderation. The exact review eligibility policy belongs in FR-REV, not here.

## 6. Validation, repeated operations and failures

- Missing or untrusted actor identity shall not result in access to a protected operation.
- Invalid profile or registration input shall not create a valid registered state or overwrite valid data.
- Repeated requests shall preserve identity uniqueness and must not create duplicate business effects where the operation is idempotent under NFR-01.
- An unauthorized operation shall not modify the target or disclose its private contents.
- A stale Telegram menu or callback shall not override current authorization.
- A failure to persist required registration or consent data shall not be represented as successful completion.
- Infrastructure and authorization failures shall not expose internal exception details, credentials or sensitive personal data through the bot.

### Proposed implementation-facing acceptance refinements

These are recommended refinements for owner review, not approved technical design or additional product features:

- Enforce one logical application identity per trusted Telegram user ID with a persistence uniqueness guarantee; concurrent first-entry attempts should converge without creating multiple identities.
- Evaluate effective privileges against current authoritative state rather than treating old UI state or long-lived claims as permanently valid. The precise revocation consistency and in-flight request policy belongs to OQ-002 and OQ-034.
- Keep registration progress, consent evidence and administrative permissions conceptually distinct rather than using a single overloaded role or account-status field.

No enum values, ORM tables, token format, caching strategy or permission storage model are prescribed here.

## 7. Acceptance criteria

The following are planned acceptance scenarios, not executed tests. Scenarios that depend on open decisions cannot be considered fully specified until those decisions are approved.

| ID | Scenario | Expected result |
|---|---|---|
| AC-ID-01 / ID-001 | An actor supplies another user's identifier as input while acting through their own trusted context. | The supplied identifier does not change the acting identity or grant access to the other user's private records. |
| AC-ID-02 / ID-002 | A new Telegram user invokes `/start` and completes approved registration and required consent. | A valid registered identity is available and role-appropriate navigation is presented. Pending OQ-001 for exact inputs and steps. |
| AC-ID-03 / ID-002 | The same registered user invokes `/start` again. | The existing identity is recognized; no duplicate identity is created. |
| AC-ID-04 / ID-003 | A user attempts to modify another user's profile or submits invalid profile data. | The operation is rejected; the target profile remains unchanged. |
| AC-ID-05 / ID-004 | A user attempts an operation requiring consent that has not been provided. | The protected operation is not performed. Pending OQ-001 for exact consent gates and withdrawal semantics. |
| AC-ID-06 / ID-005 | A registered user acts as owner of one listing and renter for another. | Both eligible workflows are available without requiring mutually exclusive global roles. |
| AC-ID-07 / ID-005, ID-006 | A user invokes a forged or stale callback to mutate a listing belonging to another user. | The application denies the operation; no unauthorized change occurs. |
| AC-ID-08 / ID-007 | A non-administrator attempts to approve a listing, resolve a dispute or read private bot feedback. | Access is denied for each operation without the corresponding permission. Exact permission matrix pending OQ-002. |
| AC-ID-09 / ID-007 | An authorized administrator performs an applicable auditable decision. | The decision is attributable to the actor and retains the required reason/time according to the owning feature. |
| AC-ID-10 / ID-008 | An unauthorized internal caller attempts a protected operation. | The call is rejected; service access does not bypass authorization. Mechanism pending OQ-034. |
| AC-ID-11 / ID-009 | Invalid input or a failed operation occurs during registration or profile management. | Russian-language failure feedback is safe, and logs do not disclose secrets or sensitive content. |

Concurrent first-registration tests and permission-revocation tests should be added when the corresponding refinements and policies are approved. The testing strategy and exact integration tests belong in engineering documentation and bounded implementation tasks.

## 8. Open decisions and implementation gates

The authoritative unresolved-question register is [OPEN_QUESTIONS.md](../OPEN_QUESTIONS.md). These references do not close or change its entries.

| Reference | Required decision | Affected scope |
|---|---|---|
| OQ-001 | Mandatory registration/profile data, consent versions, recording and withdrawal effects | Registration, profile validation, consent-dependent access |
| OQ-002 | Administrative permission granularity, grant/revoke authority and dispute access policy | Administrative authorization and management |
| OQ-012 | Permitted contact fields and consent for disclosure | Contact-related profile data and publication |
| OQ-030 | Rate limits and policy when the rate-limit backend is unavailable | Abuse controls |
| OQ-031 | Retention, deletion/anonymization and account removal consequences | Identity and consent lifecycle |
| OQ-034 | Internal identity propagation, service authentication and error contracts | Gateway-to-Marketplace integration |

Recommended questions to resolve as part of OQ-001 and OQ-002 (not accepted defaults): Which actions, if any, can be performed before registration? How are Telegram profile changes synchronized? How is the initial administrator provisioned? Who may revoke permissions and what is the effect on in-flight actions? Are suspension or blocking capabilities needed in the MVP? Do not implement a new account lifecycle solely on the basis of these questions.

Only implementation work that depends on unresolved answers is blocked. Approved, independent identity/access behavior may be implemented through bounded core-first tasks.

## 9. Related documents and exclusions

Existing source documents used for this draft:

- [REQUIREMENTS.md](../REQUIREMENTS.md): FR-ID, NFR-01, NFR-03, NFR-04, NFR-08, AC-01 and related functional requirements.
- [GLOSSARY.md](../GLOSSARY.md): canonical domain terminology.
- [OPEN_QUESTIONS.md](../OPEN_QUESTIONS.md): unresolved decisions.
- [DOCUMENTATION_POLICY.md](../../engineering/DOCUMENTATION_POLICY.md): ownership and approval rules.

Planned related documents include the feature specifications named in section 5, `docs/architecture/CONTEXT_MAP.md`, `DATA_ARCHITECTURE.md`, `INTEGRATION_CONTRACTS.md`, and the security and testing standards. Their filenames do not establish that they have been created or approved.

The specification does not define database schemas, HTTP endpoint paths, service token formats, Telegram FSM state names, login/password or alternative identity providers, a general-purpose identity administration platform, or account deletion behavior not yet agreed. Identity and access remains within the Marketplace Service in the accepted initial service boundaries; the Telegram Gateway adapts trusted Telegram input and does not own the business identity database.

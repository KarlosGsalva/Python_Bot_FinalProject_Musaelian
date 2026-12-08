# Main Technical Specification

**Project:** `Python_Bot_FinalProject_Musaelian`\
**Product:** Telegram rental marketplace\
**Repository:** <https://github.com/KarlosGsalva/Python_Bot_FinalProject_Musaelian>\
**Version:** 0.2\
**Date:** 2026-12-07\
**Status:** Requirements baseline reflecting owner-approved decisions; unresolved policies remain explicitly open.\
**Target:** Graduation-project MVP. This specification defines required behavior, not implemented or verified functionality.

## 1. Purpose and scope

The product is a peer-to-peer Telegram classified-listing marketplace for physical items offered for rent. Users manage their own listings. Authorized administrators moderate content. The marketplace supports discovery, owner contact, in-bot inquiries and replies, notifications, and feedback. Rental confirmation, rental disputes, public review disputes, and safety and privacy reports are approved extensions. Rental confirmation records participant claims and administrative outcomes, not independent proof of a rental.

The product is being rebuilt in the existing repository. Preserve the official project and repository name until the graduation examination committee approves the project. Rename only after approval and explicit owner authorization.

The original graduation assignment is the foundation of this specification. Rental confirmation, rental and public review disputes, safety and privacy reporting, geographic radius search, and reliable asynchronous delivery are approved elaborations or extensions of that foundation. Preserve the original assignment separately as historical evidence; do not rewrite it to imply that later extensions were part of the original assignment.

All end-user and administrator bot interactions are in Russian. Telegram is the initial user-facing interface; internal service APIs are not public user interfaces.

## 2. Actors and permissions

- **Telegram channel reader:** may view public channel content subject to Telegram channel access, including without application registration.
- **Registered user:** a Telegram user who has completed application registration, including applicable terms acceptance and privacy notice acknowledgment. Subject to operation-specific authorization, can search listings, view listing details, read public reviews in the bot, save searches and provide eligible bot feedback.
- **Owner:** a registered user who creates and manages their own listings, receives inquiries, and participates in rental confirmation and disputes.
- **Renter:** a registered user who discovers listings, contacts owners, participates in rental confirmation and disputes, and submits eligible listing reviews.
- **Moderator (`MODERATOR`):** an explicitly authorized user who performs moderation, report handling, dispute resolution, private-feedback review and other administrative actions only within granted permissions.
- **Supermoderator (`SUPER_MODERATOR`):** the single privileged administrative role assigned exclusively to the project owner. The application must not support additional supermoderators, role transfer, replacement or elevation to this role.

Owner and renter are contextual roles of one account. The same user can act in either role. Administrator denotes a moderator or supermoderator with the explicit permission for the operation. Administrative permissions may be grouped into roles. They must not be inferred from listing ownership or Telegram UI visibility. Administrative authority does not override domain invariants, privacy requirements or operations reserved for the listing owner. System workers operate with restricted service permissions, not end-user authority.

## 3. Functional requirements

Requirement identifiers are stable references for feature specifications, implementation tasks, and acceptance evidence. Detailed rules and edge cases belong in the referenced feature specifications. Section 9 links to the feature specifications.

### FR-ID — Identity and access

The system shall support entry through `/start`, registration, profile management, required consent, and role-appropriate navigation. Registration shall identify users by trusted Telegram user ID, collect only necessary profile information, and record acceptance of terms and acknowledgment of privacy notices. Phone number and email address are optional during the MVP; users shall be able to register and use the marketplace without them. Keep contact details private by default and require separate explicit consent for direct contact disclosure. The exact mandatory profile fields and detailed consent lifecycle remain open.

Searching listings, viewing listing details and reading public reviews inside the bot shall require completed application registration, applicable terms acceptance and privacy notice acknowledgment. Establish the actor from trusted Telegram context and enforce current operation-specific authorization separately. Separate direct-contact disclosure consent is required only for the applicable disclosure, and ordinary eligible access remains available without it. Public Telegram channel content follows FR-PUB and Telegram channel access rules.

Enforce explicit user, administrative and service permissions in application use cases. Through controlled bootstrap, provision the sole supermoderator with all defined administrative permissions, including moderator permission management, and bind the role to the project owner's trusted Telegram user ID. Reject any ordinary moderator's attempt to revoke the supermoderator's role or permissions or impose administrative restrictions or sanctions on the supermoderator. Preserve the target's state on denial. The supermoderator remains subject to resource authorization, domain invariants, privacy requirements, owner-exclusive operations and applicable automatic preventive controls. Prevent unauthorized role assignment, privilege escalation and self-assignment of administrative privileges. Remaining moderator permission and assignment rules are tracked in OQ-002.

Support administrative warnings, automatic rate limits, temporary feature restrictions, temporary account suspension and permanent account suspension. Automatic rate limits are preventive controls, not administrative sanctions. Account suspension is distinct from account deletion. Preserve the approved restricted safety/privacy reporting access for suspended users. Detailed abuse criteria, sanction durations, authorization, consequences for existing listings and conversations, and sanction appeals remain open.

### FR-LST — Listing management

The system shall allow an authenticated owner to create, save as a draft, submit, edit, unpublish, request republication, and permanently delete their own listing. A listing submitted for moderation shall contain a title, description, rental price, applicable rental terms, location, and permitted contact information. The price is a finite, non-negative exact decimal amount in a specified currency for one selected rental-period unit. Zero is valid for free rentals. No business-defined maximum price shall be imposed; supported numeric precision, rounding and technical representation limits remain to be defined under OQ-004. Validate input and ownership before persisting changes. OQ-003 governs additional fields, validation details, and what an incomplete draft may omit.

Material edits require renewed moderation and remove public eligibility at commit. Owners and appropriately authorized administrators may unpublish listings. An unpublished listing remains available for the owner to edit and request republication. Public eligibility (LST-005) requires that the listing exists, is active, has valid approval for its current public content, and is not subject to an administrative restriction preventing public access or new inquiries. Republication requires satisfaction of this rule. Permanent owner-requested deletion physically removes the listing without restoration. Public details and new inquiries must remain unavailable through stale links, and user reputation survives deletion. Deletion shall not terminate existing rental-confirmation or dispute records or invalidate applicable dispute rights; retain only necessary historical context under the applicable retention and privacy policy.

### FR-MOD — Moderation

The system shall provide an authorized moderation workflow for pending listings and public reviews. Moderators shall be able to approve or reject submissions, record the required reasons and decisions, and notify affected users as specified. Rejected listings may be corrected and resubmitted by their owners. Preserve an audit trail of moderation decisions.

Public discovery, Telegram publication and new inquiries require public eligibility under LST-005. Public reviews require approval of the content actually published; changed content shall not be exposed on the basis of stale approval. Administrators may unpublish within their moderation permissions. Rental-confirmation disputes and public review disputes follow FR-DSP. Ordinary content complaints follow content moderation. Unpublishing authority does not confer permanent deletion authority. Private bot feedback is governed by FR-REV.

Support safety and privacy reports independently of ordinary disputes and their deadlines. Reports may concern users, listings, public reviews or private in-bot messages and shall remain possible regardless of the age of the reported content. The supported categories include fraud or attempted fraud, threats or blackmail, harassment or abusive behavior, unauthorized disclosure of personal data, potentially illegal content or prohibited items, impersonation, spam and malicious links. Require a category and reason; supporting evidence is optional. Validate submissions, detect duplicates, apply abuse controls and assign a review priority. Deleting reported content shall not terminate an existing report.

Authorized moderators shall review reports, record decisions, apply permitted moderation measures and sanctions, and notify affected users as appropriate. Critical, high and normal priority reports have initial review targets of 4, 24 and 72 hours respectively; these are operational targets, not guaranteed resolution deadlines or automatic closure conditions. Authorized moderators may temporarily hide affected public content to address urgent safety or privacy risks. Submission alone shall not hide content, change ratings or impose sanctions. Protect reporter identity and evidence from automatic disclosure, limit administrative access to necessary information, audit sensitive access and actions, and retain a restricted reporting mechanism for suspended users. Detailed report retention and sanction appeal policies remain open.

### FR-SRC — Listing discovery

The system shall provide combined search across listing title/description keywords, city or location, geographic radius, and minimum/maximum price per rental-period unit. Users meeting the FR-ID registration, acceptance and authorization requirements shall be able to combine supported filters, navigate paginated results, inspect listing details, and receive an explicit no-results response. Public results shall contain only listings satisfying LST-005 and the selected criteria, including free listings when they match.

Search behavior shall be consistent with saved-search matching. Prices in incompatible currencies or rental-period units shall not be compared directly. The marketplace does not convert between rental-period units or calculate a transaction total. Supported currencies, rental-period units and the presentation or ordering of mixed-unit results remain open under OQ-004; incompatible amounts must not be compared directly.

### FR-GEO — Geolocation

The system shall support a curated city catalog and coordinates voluntarily shared through Telegram. Location and radius filtering shall operate on validated geographic data. City-only search shall remain possible when a listing lacks usable coordinates; a radius query shall require a valid center and shall not match listings without suitable coordinates.

Protect precise private locations and do not expose a user's home address. The supported geographic coverage, radius bounds and default, coordinate precision, and city-center semantics shall be defined in the feature specification before implementing the affected behavior.

### FR-SAV — Saved searches

The system shall allow users to create, manage and remove saved searches containing supported combinations of search filters, and to control matching-alert opt-in. A qualifying newly approved or published listing shall be evaluated against relevant saved searches. Only matching listings satisfying LST-005 shall generate alerts; respect current subscriptions and revalidate listing eligibility before delivery. Apply the same non-negative price and currency/period compatibility rules as FR-SRC. Define repeat-approval and duplicate-alert policy in the feature specification.

### FR-INQ — Owner contact and inquiries

The system shall allow a renter to contact the owner of a listing satisfying LST-005 through permitted direct contact when available and authorized by separate explicit disclosure consent, or through an eligible private in-bot inquiry. Persist in-bot inquiries and replies with their listing, sender, recipient and timestamps. Authorized recorded participants may read and reply under the applicable conversation policy. Administrators may read relevant private in-bot messages and necessary context only with explicit authorization for a dispute or a safety/privacy report investigation under INQ-007, INQ-010 and MOD-014. Audit this access. Evidence access grants no reply authority. Loss of public eligibility under LST-005 immediately blocks new inquiries, including through stale links. Existing conversation and reply policy remains open under OQ-012 and OQ-031.

Notify recipients of incoming inquiries and replies. Persist the business message independently of the success of Telegram notification delivery. Do not assume direct Telegram messages exchanged outside the bot are available to the system.

### FR-RNT — Rental-completion confirmation

The system shall associate rental-completion claims with a specific listing and distinct, authenticated owner and renter identities. Use a system-generated rental reference; the reference alone shall not authorize an action. The detailed issuance and participant-binding workflow must be resolved before implementation.

Support unilateral, mutual, timeout-based, and administrative confirmation methods; provide confirmation reminders and a defined automatic-confirmation deadline. Repeated confirmations shall not create duplicate business effects. An open dispute shall suspend automatic confirmation. Silence and administrative decisions shall not be represented as mutual confirmation or independent proof of rental completion.

The capability is limited to eligible marketplace-linked claims and decisions. Unrelated off-bot transactions cannot be registered retroactively. Provide reminders at 24 and 72 hours and apply the approved 14-day automatic-confirmation deadline. The rental-confirmation feature specification owns the detailed timing rules, including unresolved exceptional transitions.

### FR-DSP — Dispute resolution

The system shall allow either recorded rental participant to open a rental-confirmation dispute within the approved 90-day submission window. Record an explicit open-dispute state and permit authorized administrators to review relevant available information, request evidence, and decide whether to confirm or reject the rental confirmation. The exact window anchor, deadline boundary and exceptional lifecycle transitions remain open.

Support separate public review disputes for eligible affected parties concerning listing, owner reputation and renter reputation reviews; exclude private bot feedback. Allow submission within 30 days of public publication or publication of materially edited content; minor edits do not renew eligibility. Require a reason, permit one initial dispute and one appeal per review version, and prevent duplicate concurrent disputes. Allow an appeal within 14 days of notification of the administrative decision, based on new evidence or a material error. Notify the review author and affected party of the dispute and resolution. Target initial administrative review within 72 hours without automatic closure. Disagreement with a negative rating alone is not sufficient grounds. Apply rate limits and safeguards against knowingly abusive submissions without imposing arbitrary lifetime limits on legitimate disputes about different reviews. Safety and privacy reports under FR-MOD remain available independently of these time limits.

Preserve applicable dispute eligibility and existing case records independently of listing deletion. Deletion of a disputed review shall not terminate, suspend or otherwise alter the dispute lifecycle; the case remains associated with the respondent until resolved. Preserve the necessary relationship to the disputed content and participants, subject to privacy and retention requirements. Review deletion shall not reset dispute or appeal limits.

Administrative decisions shall record the actor, reason and time. Protect private evidence and apply abuse controls. Apply REV-005 to review edit eligibility during an open ordinary case or active appeal. Opening a dispute shall not itself grant review eligibility or permission to edit or delete another user's review. Rental-confirmation decisions, public review dispute decisions and content moderation are distinct operations. Detailed evidence requirements, retention periods and deletion procedures remain open.

Dispute decision notification follows FR-NTF, including authorized manual fallback under DSP-014. Marketplace owns ordinary review appeal eligibility and applies the notification-based period using the evidence required by DSP-011.

### FR-REV — Reviews and ratings

Reading public reviews inside the bot shall require completed registration, applicable terms and privacy acceptance, and current authorization under FR-ID.

The system shall support four categories with integer ratings from 1 through 5 and review text: owner reputation, renter reputation, listing reviews, and private bot feedback. Owner and renter reputation are independent of each other and of listing ratings, and survive listing deletion. Public reviews require moderation and self-review is prohibited. Authors alone may edit reviews, subject to the authoritative edit restriction for an open dispute concerning that review under REV-005. Authors and administrators with explicit permission retain their deletion authority. An eligible renter may submit a listing review immediately after personally confirming completion, subject to pre-moderation. Allow one logical listing review per author and listing and one private bot review per author. Eligibility, uniqueness, and rating calculation for owner and renter reputation remain open.

Display the applicable rental confirmation method and an additional open-dispute indicator on public listing reviews affected by an open rental-confirmation dispute. An already published listing review remains visible during that rental dispute, subject to independent moderation and authorized deletion. Its score is excluded from the listing rating during that period. Opening an ordinary public review dispute does not itself hide the review or remove its score from the applicable rating; exclusion requires an authorized administrative decision on established grounds. Give equal weight to all eligible, approved, non-deleted listing reviews that qualify for rating contribution, irrespective of confirmation method. A deleted review is neither public nor rating-contributing; existing dispute records remain governed by FR-DSP. Access to private bot feedback is limited to authorized administrators and its author, each within their permitted operations. Bot feedback does not affect owner reputation, renter reputation, or listing ratings.

### FR-NTF — Notifications

The system shall provide notifications for moderation outcomes, eligible saved-search matches, incoming inquiries and replies, rental confirmation reminders, and relevant dispute, review, safety-report or administrative events as defined by their feature specifications. Telegram is the primary channel. When a dispute decision cannot be delivered through Telegram under the applicable fallback policy, an authorized administrator uses an audited Marketplace workflow to attempt manual communication through an available email address or phone number voluntarily provided and authorized for that purpose. If no authorized alternative is available, use Telegram exclusively. Keep contact data private, record attempts and outcomes, and preserve the decision for later authorized access. Exact fallback activation, contact priority, sufficient notification evidence and appeal timing when no authorized channel succeeds remain open.

Persist notification intent durably, track delivery attempts and outcomes, prevent duplicate internal processing effects, respect applicable opt-outs, and apply bounded retries for recoverable failures. Before applicable delivery attempts, revalidate eligibility and authorized destination with Marketplace. Return required delivery outcomes durably to Marketplace. Never resend a Telegram-acknowledged message merely because its read state is unknown. The MVP accepts possible duplicate Telegram sends following ambiguous external outcomes; monitor the frequency of such outcomes and reported duplicates without claiming exact external deduplication.

### FR-PUB — Telegram publications

The system shall publish listings satisfying LST-005 to the configured Telegram channel and provide a link to the authoritative current listing. Enable discussion comments through a linked group where supported. When a listing loses public eligibility, block public details and new inquiries immediately in the authoritative system. Asynchronously update the original publication where possible and post an official status comment; pin that comment where Telegram capabilities and permissions permit. Republication shall synchronize existing representations when possible. Permanent deletion requires durable synchronization intent to indicate deletion in the existing Telegram publication where supported and immediately disabling authoritative new-inquiry entry points.

Public Telegram channel content remains accessible without application registration, subject to Telegram channel access. A user following a channel link into the bot shall be guided through any incomplete registration and required terms and privacy acceptance under FR-ID. After completion, revalidate current listing eligibility under LST-005 and applicable authorization before returning listing details.

The database is authoritative. Old Telegram messages may remain accessible because external deletion, editing, and pinning are not always possible. Each use of a publication link shall apply current listing eligibility and authorization before exposing details or accepting new inquiries. Track synchronization failures, retry recoverable errors, and surface permanent failures to administrators. Verify actual discussion-thread pinning behavior before promising that capability.

## 4. Non-functional requirements

- **NFR-01 — Correctness and consistency:** enforce business invariants, explicit transaction boundaries, appropriate database constraints, concurrency-safe state transitions, and idempotent handling of repeated commands and events. Monetary values must use exact decimal representation, explicit currency and a rental-period unit; timestamps must be timezone-aware and stored in UTC.
- **NFR-02 — Reliability and recoverability:** persist business changes and required outbound events atomically. Recover pending work after process or infrastructure failure. Distinguish internal event processing, external API acceptance and unknown delivery outcomes. Do not claim exactly-once external Telegram delivery.
- **NFR-03 — Security:** enforce server-side authorization, trusted actor identity, input validation, least privilege, service authentication, secret management, and rate limits. Do not expose private data in public responses or logs.
- **NFR-04 — Privacy and auditability:** collect required consent, restrict contact details and dispute evidence, and record security-sensitive and administrative decisions with attributable audit records. Define retention and deletion policies before implementation of affected features.
- **NFR-05 — Maintainability and testability:** use explicit domain and service boundaries, cohesive modules, inward source-code dependencies, testable application use cases, and documented integration contracts. Support future service extraction without requiring it for the MVP.
- **NFR-06 — Observability:** provide configurable service logging, correlation identifiers, sanitized failure details, and visibility into notification retries, unknown outcomes, and internal deduplication. Keep operational logs distinct from authoritative business audit records.
- **NFR-07 — Deployment and reproducibility:** provide reproducible dependency management, reviewed migrations, documented configuration, Docker Compose startup, and automated verification in CI. Keep secrets and private development materials out of submitted artifacts.
- **NFR-08 — Usability:** provide Russian-language bot interaction, meaningful validation and failure messages, and understandable labels for confirmation and dispute states.

The initial administrative review targets in FR-DSP and FR-MOD are approved operational targets, not guaranteed service levels. Quantitative performance, capacity, availability, recovery-time and data retention targets remain open. Do not invent numerical service-level objectives or claim measured performance; define and verify applicable targets before making such claims.

## 5. Mandatory technical constraints

These are high-level accepted constraints. Architectural rationale, detailed designs, dependency versions, and engineering procedures belong in architecture and engineering documents.

- Use strategic and tactical DDD, Clean Architecture, and Ports and Adapters. Each service owns its core. Implement and test pure Python domain rules and application use cases and ports first using red-green-refactor, in-memory adapters, and minimal executable interfaces. Integrate persistence, messaging, HTTP, and Telegram incrementally. Product release milestones and development order serve different purposes.
- Start with three independently deployable microservices: Telegram Gateway, Marketplace Service, and Notification Service. Preserve explicit data ownership and allow later extraction of additional services. The gateway owns interaction state, not marketplace business records.
- Marketplace and Notification Service own separate logical databases, credentials, DAL implementations and migration histories. No cross-service database queries or shared domain or ORM models. Version service contracts.
- Use CPython 3.14.x and uv with a single committed root lockfile under the approved workspace convention. Use pytest, Ruff and the approved type checker. Select compatible supported dependencies when introducing each layer. [Initial Marketplace core tooling](../engineering/CODE_STANDARDS.md#initial-marketplace-core-tooling), [Workspace and service packages](../engineering/CODE_STANDARDS.md#workspace-and-service-packages)
- Target aiogram 3 with native FSM and Redis, FastAPI for internal HTTP APIs, async SQLAlchemy 2 with psycopg 3, PostgreSQL/PostGIS, Alembic, Pydantic v2, RabbitMQ, Docker Compose, and GitHub Actions. Introduce them incrementally. Do not introduce aiogram-dialog, including transitively. Use psycopg 3 as the sole PostgreSQL driver.
- Use PostgreSQL Transactional Outbox with RabbitMQ, publisher confirmations, reliable consumer processing, deduplication, and recovery. Kafka is outside the initial architecture.
- Use Python standard `logging` only; do not add `structlog` or `loguru`.

## 6. System acceptance criteria

The following criteria define observable graduation-project MVP behavior. Detailed acceptance scenarios belong in feature specifications; the testing strategy defines the appropriate test levels and coverage evidence.

- **AC-01 (FR-ID, NFR-03, NFR-08):** verify trusted Telegram identity and registration without phone or email. Verify that search, listing details and public review reads inside the bot require completed registration and applicable terms acceptance and privacy notice acknowledgment. Verify that an otherwise eligible user can use those operations without direct-contact disclosure consent and that direct disclosure still requires separate consent. Verify role-aware navigation, explicit permission checks and the single project-owner supermoderator. Check that representative user and administrator bot flows display Russian-language menus and meaningful validation and failure messages. Reject attempts to create, transfer or elevate to an additional supermoderator and unauthorized owner, participant and administrative actions.
- **AC-02 (FR-LST, FR-MOD):** valid listing creation, including free rentals and technically representable prices without a business maximum, persists data; negative or non-finite prices and other invalid input are rejected; a pending listing is not public; approval makes an eligible listing discoverable; rejection records a reason and informs the owner; materially changed public content loses eligibility at commit and requires renewed moderation. Verify that even an approved active listing subject to an administrative restriction is not publicly accessible and cannot receive new inquiries. Authorized moderators can view permitted entries and receive an explicit empty result when there are none. Unauthorized queue access is denied. Owners and authorized administrators can unpublish. Owners retain edit and republication access subject to restrictions and current approval. Owner-requested permanent deletion removes the listing without restoration.
- **AC-03 (FR-SRC, FR-GEO):** verify that in-bot search and listing details enforce FR-ID registration, applicable acceptance and authorization. Combined keyword, location, radius and per-unit price searches return only matching listings satisfying LST-005, including matching zero-price listings, without comparing incompatible currency/period amounts. Verify handling of missing coordinates, pagination and empty results.
- **AC-04 (FR-SAV, FR-NTF):** a matching eligible listing generates a durable alert for an opted-in saved search; nonmatching, publicly ineligible or opted-out cases do not generate inappropriate delivery; revalidate eligibility before delivery.
- **AC-05 (FR-INQ, FR-NTF):** permitted owner contact is available; in-bot messages and replies persist with correct participants and listing association; notification failure does not lose the stored inquiry. Loss of LST-005 eligibility blocks new inquiries immediately. Verify authorized participant reads and replies, and auditable, case-limited administrative evidence reads for both disputes and safety or privacy reports. Deny unrelated or unauthorized reads and replies attempted under evidence-access authority.
- **AC-06 (FR-RNT, FR-DSP, NFR-08):** confirmation methods, reminders, timeout, dispute deadline, administrative decisions and repeat/concurrent actions satisfy approved feature rules; an open rental-confirmation dispute blocks automatic confirmation. Verify that the bot uses understandable Russian labels for the confirmation methods and rental-confirmation dispute states it presents. Listing deletion does not invalidate applicable dispute rights or terminate an existing case.
- **AC-07 (FR-REV, NFR-08):** the four review categories remain distinct. Verify that reading public reviews inside the bot requires completed registration, applicable acceptance and authorization under FR-ID. Verify approved eligibility, the separate uniqueness rules for listing reviews and private bot feedback, rating bounds, public moderation, self-review rejection, author-only editing, and authorized deletion. Verify that an edit during an open dispute on that review or its active appeal is denied without changing state, and that edit eligibility is re-evaluated after closure under REV-005. Verify truthful, understandable Russian listing-review labels, rental-confirmation dispute exclusion, ordinary review dispute treatment, authorized rating exclusion and equal-weight eligible listing ratings. Authorized deletion of a disputed review removes it from public output and ratings while preserving the dispute and respondent association. Owner and renter reputation remain independent and survive listing deletion. Bot feedback remains private.
- **AC-08 (FR-PUB):** listings satisfying LST-005 can be published and readers with Telegram channel access can view public channel content without application registration. Following a channel link while unregistered leads to registration and required acceptance before any in-bot listing details are returned. After completion, verify current LST-005 eligibility and authorization, including when either changes during registration. Unpublishing and republication synchronize when supported. Permanent deletion removes access through stale links, prevents new inquiries, and creates durable intent to update the existing post to indicate deletion where supported. External failures are recoverable or visible to authorized operators and do not change authoritative eligibility.
- **AC-09 (NFR-01, NFR-02, FR-NTF):** demonstrate recovery of committed but unpublished events, idempotent consumer processing and bounded delivery retries under controlled failures. Verify authoritative revalidation before applicable delivery attempts, durable return events and idempotent processing of returned outcomes. Verify duplicate-risk handling for ambiguous Telegram outcomes.
- **AC-10 (NFR-03–NFR-07):** demonstrate reviewed migrations, automated tests, measured domain/application coverage against the agreed target of at least 90%, safe configuration, Docker build and startup, and reproducible setup. Report actual results and limitations rather than assumed success.

- **AC-11 (FR-DSP, FR-REV, FR-NTF, NFR-08):** public review disputes enforce the approved scope, 30-day publication-based window, material-version renewal, reason, one initial dispute and one appeal per version, duplicate prevention, 14-day appeal window and authorized decisions. Verify concurrent case opening or appeal acceptance and review editing against REV-005 and the published-version rules. Verify participant notifications, understandable Russian labels for the dispute and appeal states shown in the bot, and that a missed review target does not close the case. Verify Telegram-first decision delivery, audited manual fallback using an authorized optional contact, Telegram-only handling without that contact, and durable outcome evidence. Verify that failed delivery or a manual attempt alone does not start the appeal period and that the decision remains available for authorized access.
- **AC-12 (FR-MOD, FR-ID, NFR-03, NFR-04):** safety and privacy reporting supports the approved categories and objects without ordinary dispute deadlines. Verify mandatory category/reason, optional evidence, priority handling, duplicate prevention, confidentiality, audit, authorized temporary protective measures, preservation after content deletion, and restricted reporting access for suspended users. Submitting a report alone does not impose sanctions or hide content. Verify that missed operational review targets do not close reports automatically.
- **AC-13 (FR-ID, FR-MOD, NFR-03):** support the five approved sanction and preventive restriction types, with automatic rate limits distinct from administrative sanctions. Verify that controlled bootstrap grants all defined administrative permissions to the sole supermoderator, including moderator permission management. Verify that ordinary moderator attempts to revoke the supermoderator's role or permissions or impose administrative restrictions or sanctions are denied without changing the target's state. Verify that explicit permission checks, resource and privacy rules, owner-exclusive operations and applicable automatic preventive controls still apply. Verify applicable restriction enforcement under approved feature policies. Sanction details marked open remain unresolved.

## 7. MVP exclusions

- Online-store and transactional marketplace features, including booking, payments, contracts, rental-duration or date-range management, transaction total calculation, item transfer and return management, and retroactive registration of unrelated off-bot transactions.
- Independent verification of physical handover, payment, or rental-contract performance.
- A separate public web or mobile application.
- Kafka, recommendation engines, analytics platforms, and additional microservices without a separately approved requirement.
- External geocoding providers in the initial city-catalog and Telegram-coordinate approach.
- Guaranteed removal of all historical Telegram publications, guaranteed per-thread pinned comments, exactly-once Telegram sends, or read receipts.
- Mandatory phone collection, phone verification and phone-based account recovery are deferred to post-MVP evaluation. Optional contact-based fallback for dispute decision notifications remains in scope; automated email or SMS infrastructure is not implicitly approved.
- Additional supermoderators, supermoderator appointment, replacement, elevation and role-transfer workflows.

## 8. Open decisions and change control

The [open-questions register](OPEN_QUESTIONS.md) owns unresolved policy, design and evidence decisions. The feature specifications identify which of those questions affect each feature. Resolve only the questions needed for the work in scope. Defer behavior that depends on an unresolved answer and apply approved rules to independent work.

The main specification owns system scope and top-level requirements. Feature specifications own detailed business rules. Accepted ADRs own architectural decisions. Engineering and operations documents own their respective standards and procedures. Conflicts or gaps must be reported to the project owner rather than silently resolved. Update affected requirement references and acceptance evidence when an approved decision changes.

## 9. Feature specification references

The linked feature specifications own detailed requirements and acceptance scenarios.

| Requirement | Feature specification |
|---|---|
| FR-ID | [specifications/identity-and-access.md](specifications/identity-and-access.md) |
| FR-LST | [specifications/listings.md](specifications/listings.md) |
| FR-MOD | [specifications/moderation.md](specifications/moderation.md) |
| FR-SRC | [specifications/listing-search.md](specifications/listing-search.md) |
| FR-GEO | [specifications/geolocation.md](specifications/geolocation.md) |
| FR-SAV | [specifications/saved-searches.md](specifications/saved-searches.md) |
| FR-INQ | [specifications/inquiries.md](specifications/inquiries.md) |
| FR-RNT | [specifications/rental-confirmation.md](specifications/rental-confirmation.md) |
| FR-DSP | [specifications/disputes.md](specifications/disputes.md) |
| FR-REV | [specifications/reviews.md](specifications/reviews.md) |
| FR-NTF | [specifications/notifications.md](specifications/notifications.md) |
| FR-PUB | [specifications/telegram-publications.md](specifications/telegram-publications.md) |

## 10. Basis and document status

This requirements baseline incorporates owner-approved product and technical decisions. Detailed unresolved policies remain open and are not approved by inclusion in this document. Exact traceability to the original assignment and separate pre-review checklist remains pending under OQ-042. The review requires the exact source wording and numbering before final submission.

This document defines required behavior, not an assertion of implementation, testing, deployment or product completion. Verify implementation against the applicable requirements and acceptance criteria.

# Main Technical Specification

**Project:** `Python_Bot_FinalProject_Musaelian`  
**Product:** Telegram rental marketplace  
**Repository:** <https://github.com/KarlosGsalva/Python_Bot_FinalProject_Musaelian>  
**Intended path:** `docs/product/REQUIREMENTS.md`  
**Version:** 0.1  
**Date:** 2026-11-27  
**Status:** Draft for owner approval; incorporates previously accepted decisions.  
**Target:** Graduation-project MVP. This specification defines required behavior, not implemented or verified functionality.

## 1. Purpose and scope

The system enables Telegram users to offer physical items for rent, discover relevant offers, contact owners, and provide feedback about rental experiences and the bot. It provides moderation, saved-search alerts, private inquiries, rental-completion confirmation, and administrative dispute resolution.

The product is being rebuilt in the existing repository. Preserve the official project and repository name until the graduation examination committee approves the project. Rename only after approval and explicit owner authorization.

The original graduation assignment is the foundation of this specification. Rental confirmation, disputes, geographic radius search, and reliable asynchronous delivery are approved elaborations or extensions of that foundation. Preserve the original assignment separately as historical evidence; do not rewrite it to imply that later extensions were part of the original assignment.

All end-user and administrator bot interactions are in Russian. Telegram is the initial user-facing interface; internal service APIs are not public user interfaces.

## 2. Actors and permissions

- **Registered user:** maintains a profile and required consent; can search, save searches, and provide eligible bot feedback.
- **Owner:** a registered user who creates and manages their own listings, receives inquiries, and participates in rental confirmation and disputes.
- **Renter:** a registered user who discovers listings, contacts owners, participates in rental confirmation and disputes, and submits eligible listing reviews.
- **Administrator/moderator:** an explicitly authorized user who moderates listings and reviews, reviews private bot feedback, and resolves disputes within granted permissions.

Owner and renter are contextual roles; the same user may perform both roles on different listings. Administrative permissions must not be inferred from ownership or from Telegram UI visibility. System workers operate with restricted service permissions, not end-user authority.

## 3. Functional requirements

Requirement identifiers are stable references for feature specifications, implementation tasks, and acceptance evidence. Detailed rules and edge cases belong in the referenced feature specifications. Planned paths in section 9 do not imply that those documents already exist.

### FR-ID — Identity and access

The system shall support entry through `/start`, registration, profile management, required consent, and role-appropriate navigation. It shall identify users from trusted Telegram context, enforce user and service permissions, and prevent unauthorized access to records and administrative actions.

### FR-LST — Listing management

The system shall allow an authenticated owner to create, save as a draft, submit, edit, deactivate, and reactivate their own listing. A listing shall contain a title, description, rental price and applicable rental terms, location, and permitted contact information. Validate input and ownership before persisting changes.

Changes to approved public content shall require renewed moderation. The changed listing shall be hidden from public discovery until approved again. Deactivation shall immediately remove the listing from public discovery and prevent new inquiries against it. An unchanged previously approved listing may be reactivated without renewed moderation only when its approval remains valid.

### FR-MOD — Moderation

The system shall provide an authorized moderation workflow for pending listings and public listing reviews. Moderators shall be able to approve or reject submissions, record the required reasons and decisions, and notify affected users as specified. Rejected listings may be corrected and resubmitted by their owners. Preserve an audit trail of moderation decisions.

Only approved and active listings are eligible for public discovery and initial publication. Public listing reviews require approval before publication. Private bot feedback is governed by FR-REV.

### FR-SRC — Listing discovery

The system shall provide combined search across listing title/description keywords, city or location, geographic radius, and minimum/maximum rental price. Users shall be able to combine supported filters, navigate paginated results, inspect listing details, and receive an explicit no-results response. Public results shall contain only approved, active listings that satisfy the applicable criteria.

Search behavior shall be consistent with saved-search matching. Price comparison shall respect the applicable currency and rental period; the supported comparison and normalization rules are to be specified.

### FR-GEO — Geolocation

The system shall support a curated city catalog and coordinates voluntarily shared through Telegram. Location and radius filtering shall operate on validated geographic data. City-only search shall remain possible when a listing lacks usable coordinates; a radius query shall require a valid center and shall not match listings without suitable coordinates.

Protect precise private locations and do not expose a user's home address. The supported geographic coverage, radius bounds and default, coordinate precision, and city-center semantics shall be defined in the feature specification before implementing the affected behavior.

### FR-SAV — Saved searches

The system shall allow users to create, manage and remove saved searches containing supported combinations of search filters, and to control matching-alert opt-in. A qualifying newly approved or published listing shall be evaluated against relevant saved searches. Only eligible matching listings shall generate notifications; respect current subscription and listing visibility rules. Define repeat-approval and duplicate-alert policy in the feature specification.

### FR-INQ — Owner contact and inquiries

The system shall allow a renter to contact the owner of an eligible listing using permitted Telegram contact information, when available, or a private in-bot inquiry. Persist in-bot inquiries and replies with their listing, sender, recipient and timestamps. Only authorized participants may access the conversation, subject to explicitly authorized administrative access for a dispute.

Notify recipients of incoming inquiries and replies. Persist the business message independently of the success of Telegram notification delivery. Do not assume direct Telegram messages exchanged outside the bot are available to the system.

### FR-RNT — Rental-completion confirmation

The system shall associate rental-completion claims with a specific listing and distinct, authenticated owner and renter identities. Use a system-generated rental reference; the reference alone shall not authorize an action. The detailed issuance and participant-binding workflow must be resolved before implementation.

Support unilateral, mutual, timeout-based, and administrative confirmation methods; provide confirmation reminders and a defined automatic-confirmation deadline. Repeated confirmations shall not create duplicate business effects. An open dispute shall suspend automatic confirmation. Silence and administrative decisions shall not be represented as mutual confirmation or independent proof of rental completion.

This capability records participant claims and decisions; it is not a booking, payment, or financial settlement system. The detailed timing rules are owned by the rental-confirmation feature specification.

### FR-DSP — Dispute resolution

The system shall allow either recorded rental participant to open a dispute within the approved submission window. Record an explicit open-dispute state and permit authorized administrators to review relevant available information, request evidence, and decide whether to confirm or reject the rental confirmation.

Administrative decisions shall record the actor, reason and time. Protect private evidence and apply abuse controls. Opening a dispute shall not itself grant review eligibility. Rental-confirmation decisions and review-content moderation are distinct operations.

### FR-REV — Reviews and ratings

The system shall support integer ratings from 1 through 5 and text reviews for listings and the bot. Only eligible renters may review a listing; renter confirmation permits immediate submission subject to pre-moderation. A user may have one logical review per listing and one bot review. Owners may not review their own listings. Authors may edit or delete their own reviews.

Display the applicable rental confirmation method and an additional open-dispute indicator on public listing reviews. An already published review remains visible during an open dispute, but its rating shall not contribute to the aggregate during that period. All eligible, approved, non-deleted and non-disputed listing reviews have equal weight, irrespective of confirmation method. Bot feedback shall be private and accessible only to authorized administrators; it shall not affect listing ratings.

### FR-NTF — Notifications

The system shall provide notifications for moderation outcomes, eligible saved-search matches, incoming inquiries and replies, rental confirmation reminders, and relevant dispute or review events as defined by their feature specifications.

Persist notification intent durably, track delivery attempts and outcomes, prevent duplicate internal processing effects, respect applicable opt-outs, and apply bounded retries for recoverable failures. Never resend a Telegram-acknowledged message merely because its read state is unknown. The MVP accepts possible duplicate Telegram sends following ambiguous external outcomes; monitor the frequency of such outcomes and reported duplicates without claiming exact external deduplication.

### FR-PUB — Telegram publications

The system shall publish approved, active listings to the configured Telegram channel and provide a link to the authoritative current listing. Enable discussion comments through a linked group where supported. When a listing becomes unavailable or requires renewed moderation, update the original publication where possible and post an official status comment; pin that comment where Telegram capabilities and permissions permit. Reactivation shall synchronize existing representations when possible.

The database is authoritative. Old Telegram messages may remain accessible because external deletion, editing, and pinning are not always possible. Opening an old publication shall revalidate current listing eligibility before exposing public details or accepting new inquiries. Track synchronization failures, retry recoverable errors, and surface permanent failures to administrators. Verify actual discussion-thread pinning behavior before promising that capability.

## 4. Non-functional requirements

- **NFR-01 — Correctness and consistency:** enforce business invariants, explicit transaction boundaries, appropriate database constraints, concurrency-safe state transitions, and idempotent handling of repeated commands and events. Monetary values must use exact decimal representation, explicit currency and rental period; timestamps must be timezone-aware and stored in UTC.
- **NFR-02 — Reliability and recoverability:** persist business changes and required outbound events atomically. Recover pending work after process or infrastructure failure. Distinguish internal event processing, external API acceptance and unknown delivery outcomes. Do not claim exactly-once external Telegram delivery.
- **NFR-03 — Security:** enforce server-side authorization, trusted actor identity, input validation, least privilege, service authentication, secret management, and rate limits. Do not expose private data in public responses or logs.
- **NFR-04 — Privacy and auditability:** collect required consent, restrict contact details and dispute evidence, and record security-sensitive and administrative decisions with attributable audit records. Define retention and deletion policies before implementation of affected features.
- **NFR-05 — Maintainability and testability:** use explicit domain and service boundaries, cohesive modules, inward source-code dependencies, testable application use cases, and documented integration contracts. Support future service extraction without requiring it for the MVP.
- **NFR-06 — Observability:** provide configurable service logging, correlation identifiers, sanitized failure details, and visibility into notification retries, unknown outcomes, and internal deduplication. Keep operational logs distinct from authoritative business audit records.
- **NFR-07 — Deployment and reproducibility:** provide reproducible dependency management, reviewed migrations, documented configuration, Docker Compose startup, and automated verification in CI. Keep secrets and private development materials out of submitted artifacts.
- **NFR-08 — Usability:** provide Russian-language bot interaction, meaningful validation and failure messages, and understandable labels for confirmation and dispute states.

Quantitative performance, capacity, availability, recovery-time and retention targets have not been approved. Do not invent numerical service-level objectives or claim measured performance; define and verify applicable targets before making such claims.

## 5. Mandatory technical constraints

These are high-level accepted constraints. Architectural rationale, detailed designs, dependency versions, and engineering procedures belong in architecture and engineering documents.

- Use strategic and tactical DDD with core-first development, Clean Architecture and Ports and Adapters.
- Start with three independently deployable logical services: Telegram Gateway, Marketplace Service, and Notification Service. Preserve explicit data ownership and allow later extraction of additional services. The gateway owns interaction state, not marketplace business records.
- Marketplace and Notification Service own separate logical databases, credentials, DAL implementations and migration histories. No cross-service database queries or shared ORM entities.
- Use Python 3.14.x and uv with a committed lockfile; select compatible supported dependencies when introducing each layer.
- Target aiogram 3 with native FSM and Redis, FastAPI for internal HTTP APIs, async SQLAlchemy 2 with psycopg 3, PostgreSQL/PostGIS, Alembic, Pydantic v2, RabbitMQ, Docker Compose, and GitHub Actions. Introduce them incrementally. Do not introduce aiogram-dialog, including transitively, or an unnecessary second PostgreSQL driver.
- Use PostgreSQL Transactional Outbox with RabbitMQ, publisher confirmations, reliable consumer processing, deduplication, and recovery. Kafka is outside the initial architecture.
- Use Python standard `logging` only; do not add `structlog` or `loguru`.

## 6. System acceptance criteria

The following criteria define observable graduation-project MVP behavior. Detailed acceptance scenarios belong in feature specifications; the testing strategy defines the appropriate test levels and coverage evidence.

- **AC-01 (FR-ID, NFR-03):** registration, consent and role-aware navigation work; unauthorized owner, participant and administrative actions are rejected.
- **AC-02 (FR-LST, FR-MOD):** valid listing creation persists data; invalid input is rejected; a pending listing is not public; approval makes an eligible listing discoverable; rejection records a reason and informs the owner; changed public content returns to moderation; deactivation and eligible reactivation follow the approved rules.
- **AC-03 (FR-SRC, FR-GEO):** combined keyword, location, radius and price searches return matching approved active listings only; missing coordinates are handled correctly; pagination and empty results work.
- **AC-04 (FR-SAV, FR-NTF):** a matching eligible listing generates a durable alert for an opted-in saved search; nonmatching, inactive or opted-out cases do not generate inappropriate delivery.
- **AC-05 (FR-INQ, FR-NTF):** permitted owner contact is available; in-bot messages and replies persist with correct participants and listing association; notification failure does not lose the stored inquiry.
- **AC-06 (FR-RNT, FR-DSP):** confirmation methods, reminders, timeout, dispute deadline, administrative decisions and repeat/concurrent actions satisfy approved feature rules; an open dispute blocks automatic confirmation.
- **AC-07 (FR-REV):** eligible review submission, pre-moderation, rating bounds, uniqueness, self-review rejection, author edits/deletion, confirmation labels, disputed-review visibility and equal-weight rating calculation operate correctly; bot feedback remains private.
- **AC-08 (FR-PUB):** approved listings can be published; stale links consult authoritative state; deactivation and reactivation synchronization are exercised; unavailable Telegram operations are handled without changing authoritative listing eligibility.
- **AC-09 (NFR-01, NFR-02, FR-NTF):** demonstrate recovery of committed but unpublished events, idempotent consumer processing and bounded delivery retries under controlled failures. Verify duplicate-risk handling for ambiguous Telegram outcomes.
- **AC-10 (NFR-03–NFR-07):** demonstrate reviewed migrations, automated tests, measured domain/application coverage against the agreed target of at least 90%, safe configuration, Docker build and startup, and reproducible setup. Report actual results and limitations rather than assumed success.

## 7. MVP exclusions

- Integrated booking/reservation inventory, payment processing, deposits, escrow, refunds, or financial settlement.
- Independent verification of physical handover, payment, or rental-contract performance.
- A separate public web or mobile application.
- Kafka, recommendation engines, analytics platforms, and additional microservices without a separately approved requirement.
- External geocoding providers in the initial city-catalog and Telegram-coordinate approach.
- Guaranteed removal of all historical Telegram publications, guaranteed per-thread pinned comments, exactly-once Telegram sends, or read receipts.

## 8. Open decisions and change control

The following details remain unresolved and must be recorded in `docs/product/OPEN_QUESTIONS.md` and resolved before implementing affected behavior:

- Supported countries, currencies, rental periods, monetary limits and rounding; location precision, radius defaults/bounds, city catalog source and coordinate semantics.
- Listing field limits, initial rental-reference issuance and binding of off-bot participants, and repeat-approval alert semantics.
- Exact anchor and boundary of the approved dispute window, whether confirmation-method changes restart it, elapsed timeout handling during disputes, and late confirmation/reopening rules.
- Handling reviews awaiting first publication during a dispute, or existing reviews after rental-confirmation rejection or insufficient evidence; review deletion/recreation semantics and rating display conventions.
- Evidence types, retention/deletion rules, precise authorization and rate-limit policies, and Telegram thread pinning feasibility.

These questions do not reopen accepted decisions about the 14-day timeout, 24/72-hour reminders, immediate unilateral review submission, the 90-day dispute window, visible but rating-excluded disputed reviews, or equal weighting. Their canonical detailed rules will be recorded in the applicable feature specifications. Until those specifications are approved, retain the existing accepted decision record; do not treat proposed edge-case behavior as approved.

The main specification owns system scope and top-level requirements. Feature specifications own detailed business rules. Accepted ADRs own architectural decisions. Engineering and operations documents own their respective standards and procedures. Conflicts or gaps must be reported to the project owner rather than silently resolved. Update affected requirement references and acceptance evidence when an approved decision changes.

## 9. Feature specification references

All paths below are relative to `docs/product/`. They are planned canonical locations, not assertions that the files currently exist.

| Requirement | Intended specification path |
|---|---|
| FR-ID | `specifications/identity-and-access.md` |
| FR-LST | `specifications/listings.md` |
| FR-MOD | `specifications/moderation.md` |
| FR-SRC | `specifications/listing-search.md` |
| FR-GEO | `specifications/geolocation.md` |
| FR-SAV | `specifications/saved-searches.md` |
| FR-INQ | `specifications/inquiries.md` |
| FR-RNT | `specifications/rental-confirmation.md` |
| FR-DSP | `specifications/disputes.md` |
| FR-REV | `specifications/reviews.md` |
| FR-NTF | `specifications/notifications.md` |
| FR-PUB | `specifications/telegram-publications.md` |

## 10. Basis and document status

Prepared from the graduation requirements discussed with the project owner, the original English user-journey diagram, the prior Web project prompt, ADR-001, the rental-confirmation and review policy, and later explicit owner approvals. Later approvals take precedence over older draft proposals (including broker selection and review eligibility). The exact original assignment text should be checked against this specification before final submission; it was not available as a standalone authoritative document during this revision.

No implementation, database schema, migration, integration test, or deployment has been verified by creating this document. Approval of this draft establishes a requirements baseline, not an assertion of product completion.

# Domain Glossary — Ubiquitous Language

**Project:** `Python_Bot_FinalProject_Musaelian`  
**Intended path:** `docs/product/GLOSSARY.md`  
**Version:** 0.1  
**Date:** 2026-11-27  
**Status:** Draft for owner approval; based on the current main specification and accepted business decisions.

## 1. Purpose and usage

This glossary defines the shared domain vocabulary used in requirements, feature specifications, conversations, domain models, tests and integration contracts. Prefer the canonical English terms in source code and engineering documentation; the Telegram interface uses Russian.

Definitions clarify meaning, not implementation. They do not establish new business rules, database schemas, aggregate boundaries, API contracts or class names. Detailed behavior belongs in the relevant feature specification; system scope belongs in [REQUIREMENTS.md](REQUIREMENTS.md). An unresolved rule must remain open rather than be decided through a glossary definition.

## 2. Identity and access (FR-ID)

| Canonical term | Definition |
|---|---|
| User | A person represented by an application identity associated with trusted Telegram identity information. |
| Registered user | A user who has completed the applicable registration requirements. Required consent and authorization must still be checked for protected actions. |
| User profile | The user information maintained by the marketplace, subject to validation and privacy rules. |
| Owner | A registered user who owns a particular listing and is authorized to manage it. Ownership is contextual, not a global administrative role. |
| Renter | A registered user seeking or arranging rental of an item from an owner; for a rental confirmation, the specifically recorded renter. |
| Participant | One of the distinct recorded actors in an inquiry or rental confirmation, according to that record's context. |
| Administrator | A user with explicitly granted administrative permissions, including authorized dispute resolution and access to private bot feedback. |
| Moderator | A user authorized to make moderation decisions. A moderator does not automatically possess every administrative permission. |
| Consent | A recorded permission or acceptance given by a user for a specified purpose, such as exposing contact information when required. |

## 3. Listings, moderation and publications (FR-LST, FR-MOD, FR-PUB)

| Canonical term | Definition |
|---|---|
| Classified-listing marketplace | A peer-to-peer service for publishing and discovering rental offers and contacting other users. Booking, payment and transaction management are outside the product scope. |
| Item | A physical object offered for rental. An item is not the same concept as the listing that describes the offer. |
| Listing | An owner's offer to rent an item, including its description, price, rental terms, location and permitted contact information. |
| Draft listing | A listing saved before submission for moderation; it is not publicly discoverable. |
| Listing submission | A request to review a listing for publication. Submission is not approval. |
| Moderation | The authorized review of a listing or public listing review before publication. |
| Moderation decision | An attributable approval or rejection of a submission, including required decision information. |
| Approval | A positive moderation decision. Approval alone does not guarantee current public visibility or successful Telegram publication. |
| Rejection | A negative moderation decision. Rejection of content is distinct from rejecting a rental confirmation. |
| Active listing | A listing whose activation state permits availability, subject to approval and other applicable visibility rules. Active does not by itself mean approved. |
| Publicly discoverable listing | An approved, active listing eligible to appear in public discovery and listing details. |
| Material edit | A change to owner-controlled public listing content that requires renewed moderation. Detailed field and validation rules belong in the listing specification. |
| Unpublishing | A reversible owner or authorized administrator action that removes public eligibility and blocks new inquiries while preserving owner edit and republication access. |
| Republication | Restoration of public eligibility after an owner request, valid approval of current content, active status, and clearance of applicable administrative restrictions. |
| Permanent listing deletion | An authorized owner-requested physical removal without restoration. Historical links cannot expose the listing or start new inquiries. User reputation survives. |
| Telegram publication | An external Telegram channel message representing a listing and linking to its authoritative current representation. It is not the listing record itself. |
| Status comment | An official comment communicating a listing's current availability or moderation-related status in a linked Telegram discussion, where supported. |
| Publication synchronization | Updating external Telegram representations to reflect current marketplace state; this may fail independently of the business change. |

## 4. Discovery and geolocation (FR-SRC, FR-GEO, FR-SAV)

| Canonical term | Definition |
|---|---|
| Discovery | The business capability for finding eligible rental listings, including search, filtering and saved-search matching; not infrastructure service discovery. |
| Search criteria | The supported combination of filters used to find listings, including keyword, location, radius and rental price. |
| Keyword | User-provided text used to match listing titles or descriptions under the defined search policy. |
| Rental price | An exact decimal amount in a specified currency for one selected rental-period unit. |
| Currency | The monetary unit of a rental price; supported currencies are specified separately. |
| Rental-period unit | The single pricing unit, such as an hour or a day. It does not specify the duration of a rental. |
| Price range | Optional lower and upper rental-price bounds, interpreted under the applicable currency and rental-period unit comparison rules. |
| City catalog | The curated set of supported city/location records used for location selection and search. |
| Location | Geographic information associated with a listing or search; it may be represented by a city and, where available, coordinates. |
| Coordinates | A geographic position voluntarily supplied through Telegram or represented in the approved location model; not a public street address by default. |
| Search center | The geographic point from which a radius search measures distance. City-center semantics are not yet finalized. |
| Search radius | The maximum geographic distance from the search center within which a listing with usable coordinates may match. |
| Saved search | A user's persisted search criteria that can be managed and reused and may have matching alerts enabled. |
| Matching listing | A listing satisfying the relevant search criteria and applicable eligibility rules. |
| Matching alert | A notification generated for an eligible saved-search match when the relevant subscription and alert rules permit it. |

## 5. Contact and inquiries (FR-INQ)

| Canonical term | Definition |
|---|---|
| Contact information | Permitted details or a Telegram contact mechanism through which a renter may reach an owner, subject to consent and access rules. |
| Direct contact | Communication using Telegram outside the marketplace's in-bot inquiry capability. The application cannot assume access to this conversation history. |
| Inquiry | A private in-bot message from a renter to the owner of an eligible listing, associated with the listing and its participants. |
| Reply | A response within an in-bot inquiry conversation, attributable to its authenticated sender and recipient. |
| Inquiry conversation | The associated persisted inquiry and replies accessible only to authorized actors. The exact threading model belongs in the inquiry specification. |

## 6. Rental confirmation and disputes (FR-RNT, FR-DSP)

| Canonical term | Definition |
|---|---|
| Rental | An arrangement between an owner and a renter concerning use of an item. The MVP does not implement booking inventory, payment or settlement. |
| Rental confirmation | The marketplace record of participant claims and applicable decisions about completion of a rental, bound to a listing and distinct owner and renter identities. It is not independent evidence of payment, handover or contract performance. |
| Rental reference | A system-generated identifier associated with a rental confirmation. Possessing the reference does not authorize an action. Initial issuance and participant binding remain open design questions. |
| Participant confirmation | An authenticated participant's own statement confirming rental completion. It does not represent the other participant's statement. |
| Confirmation method | The basis on which a rental-completion claim is currently recognized: unilateral, mutual, timeout-based or administrative. It is separate from dispute and review-moderation status. |
| Unilateral confirmation | Confirmation provided by one recorded participant without confirmation from the other. |
| Mutual confirmation | Confirmation provided independently by both recorded participants. |
| Timeout-based confirmation | The applicable automatic transition following an unanswered confirmation period, subject to eligibility conditions and the absence of an open dispute. Silence is not mutual consent or independent verification. |
| Administrative confirmation | Confirmation resulting from an authorized administrator's decision. It must not be described as mutual confirmation. |
| Outstanding participant | The recorded participant whose response to a confirmation remains outstanding. |
| Confirmation reminder | A notification requesting a response from the outstanding participant under the rental-confirmation policy. |
| Dispute | A participant's formal challenge to a rental confirmation that may require administrative review. Opening one does not itself grant review eligibility. |
| Content complaint | A report about listing or review content, handled through content moderation. |
| Open dispute | A dispute that remains unresolved and subject to the open-dispute rules, including suspension of automatic confirmation. The complete lifecycle and terminal states belong in the dispute specification. |
| Dispute submission window | The permitted period in which a participant may open a dispute. Its duration is approved; the precise deadline anchor and boundary remain unresolved. |
| Dispute evidence | Relevant available information, statements or voluntarily supplied material considered by authorized administrators in a dispute. |
| Dispute resolution | The authorized administrative decision concerning a disputed rental confirmation, distinct from content moderation. |
| Rejected rental confirmation | A claim rejected through the applicable administrative decision. Rejection is not by itself a finding of fraud. |
| Audit record | An attributable record of a significant business or administrative decision, including the actor, time and required decision information. It is distinct from operational logging. |

## 7. Reviews and ratings (FR-REV)

| Canonical term | Definition |
|---|---|
| Review | A user's integer rating and text in one of four categories: owner reputation, renter reputation, listing review, or private bot feedback. |
| Owner reputation | Reviews and rating of a user in their contextual role as owner. Independent of renter reputation and listing ratings, and preserved after listing deletion. |
| Renter reputation | Reviews and rating of a user in their contextual role as renter. Independent of owner reputation and listing ratings, and preserved after listing deletion. |
| Listing review | A review by an eligible renter associated with a particular listing and its supporting rental confirmation. |
| Private bot feedback | A review of the bot. Access is limited to authorized administrators and its author, each within their permitted operations. It does not contribute to owner reputation, renter reputation, or listing ratings. |
| Review author | The user who created the review and is authorized to edit or delete their own review under the applicable rules. |
| Review eligibility | The business conditions governing whether a user may submit or retain a review in the applicable category. Eligibility does not equal content approval. |
| Rating | The integer score in a review, from 1 through 5. It is not a confirmation method or trust score. |
| Listing rating | The equal-weight arithmetic mean of eligible, approved, non-deleted reviews of a specific listing without an open dispute. Its empty-result presentation and display rounding remain unresolved. Owner and renter reputation are separate. |
| Review moderation | Authorized content review deciding whether a public review may be published, independent of rental-confirmation decisions. |
| Published review | A public review that has passed applicable publication requirements and is publicly visible. |
| Confirmation label | The public indication of the applicable rental confirmation method associated with a listing review. |
| Dispute indicator | An additional public indication that the associated rental confirmation is disputed. An already published disputed listing review remains visible. Its score is excluded from the listing rating during the open dispute. |

## 8. Notifications (FR-NTF)

| Canonical term | Definition |
|---|---|
| Notification | An intended communication to a user about an applicable marketplace event or reminder. It is distinct from the business event and from an individual delivery attempt. |
| Notification intent | The durable representation of the need to notify a recipient, subject to applicable eligibility and subscription rules. |
| Recipient | The user to whom an inquiry, reply or notification is addressed, according to its context. |
| Delivery attempt | An individual attempt to send a notification through an external delivery adapter. |
| Acknowledged delivery | A send accepted by Telegram, as evidenced by a successful API response. It does not establish that the recipient received or read it. |
| Unknown delivery outcome | A situation in which the application cannot determine whether Telegram accepted a send, for example following an ambiguous failure. |
| Duplicate notification | More than one external notification for the same intended communication. Internal deduplication reduces this risk but does not guarantee exactly-once Telegram sends. |
| Opt-in / opt-out | A user's choice to enable or disable a notification category where the applicable policy permits it. |

## 9. Terminology boundaries

- Prefer **listing** over advertisement, ad, product or post when referring to the marketplace offer. Use **Telegram publication** for the external message and **item** for the physical object.
- Prefer **owner** and **renter** over seller and buyer. Do not imply that the marketplace sells items.
- Prefer **rental confirmation** and **rental reference** over order and order number for the MVP confirmation capability. A confirmation is not a booking, purchase or payment transaction.
- Distinguish listing activation, moderation approval, public visibility and Telegram publication state. These are not interchangeable.
- Distinguish confirmation method, dispute status, dispute resolution and review moderation. Do not collapse them into one combined business status.
- For listing reviews, distinguish eligibility, moderation approval, public visibility, and contribution to the listing rating. A visible listing review may be excluded from that rating.
- Do not use verified rental as a synonym for a unilateral, timeout-based or administrative claim. Mutual confirmation is also not independent proof of rental performance.
- Distinguish business messages from delivery attempts, API acknowledgement from read status, and business audit records from operational logs.

## 10. Suggested Russian interface terminology

These are proposed translations for consistent interface design, not approved screen copy or final localization keys.

| English term | Suggested Russian label |
|---|---|
| Listing | Объявление |
| Owner | Владелец |
| Renter | Арендатор |
| Saved search | Сохранённый поиск |
| Inquiry | Запрос владельцу |
| Rental confirmation | Подтверждение аренды |
| Rental reference | Номер подтверждения аренды |
| Unilateral confirmation | Подтверждено одной стороной |
| Mutual confirmation | Подтверждено обеими сторонами |
| Timeout-based confirmation | Подтверждено автоматически по истечении срока |
| Administrative confirmation | Подтверждено администратором |
| Content complaint | Жалоба на содержимое |
| Open dispute | Открыт спор |
| Listing review | Отзыв об объявлении |
| Private bot feedback | Отзыв о боте |
| Listing rating | Рейтинг объявления |
| Notification | Уведомление |

## 11. Ownership and references

- The [main technical specification](REQUIREMENTS.md) owns product scope and top-level requirements; its feature identifiers are used throughout this glossary.
- Detailed feature specifications under `specifications/` own business policies, state transitions, validation, permissions and acceptance criteria. Their planned paths are indexed in the main specification.
- `OPEN_QUESTIONS.md` is the planned register of unresolved business decisions. Do not use this glossary to settle those decisions.
- `../architecture/CONTEXT_MAP.md` and `../architecture/DOMAIN_MODEL.md` are planned locations for strategic and tactical DDD design. The glossary does not assign aggregate or service boundaries.
- `../engineering/DOCUMENTATION_POLICY.md` defines ownership and change control.

Technical infrastructure terms such as Transactional Outbox, RabbitMQ, DAL, integration event, publisher confirmation and consumer acknowledgement belong in architecture or engineering documentation unless their business-facing meaning requires a domain definition.

Review glossary changes alongside affected requirements, feature specifications, domain models, contracts and tests. Add new terms only when they clarify a real concept. No implementation status is asserted by this document.

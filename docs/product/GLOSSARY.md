# Domain Glossary — Ubiquitous Language

**Project:** `Python_Bot_FinalProject_Musaelian`
**Version:** 0.2
**Date:** 2026-12-07
**Status:** Reconciled vocabulary reflecting owner-approved product decisions; unresolved policies remain open.

## 1. Purpose and usage

This glossary defines the shared domain vocabulary used in requirements, feature specifications, conversations, domain models, tests and integration contracts. Prefer the canonical English terms in source code and engineering documentation; the Telegram interface uses Russian.

Definitions clarify meaning, not implementation. They do not establish new business rules, database schemas, aggregate boundaries, API contracts or class names. Detailed behavior belongs in the relevant feature specification; system scope belongs in [REQUIREMENTS.md](REQUIREMENTS.md). An unresolved rule must remain open rather than be decided through a glossary definition.

## 2. Identity and access (FR-ID)

| Canonical term | Definition |
|---|---|
| User | A person represented by an application identity associated with a trusted Telegram user ID. |
| Telegram user | A person identified from trusted Telegram context whose application registration may be incomplete. |
| Telegram user ID | The stable identifier supplied by trusted Telegram context; a username, phone number or user-supplied identifier is not equivalent to authenticated identity. |
| Application registration | Completion of the required profile and applicable terms acceptance and privacy notice acknowledgment under ID-002 and ID-004. Phone and email are optional. |
| Registered user | A Telegram user who has completed application registration. In-bot listing search, listing details and public review reads also require current applicable acceptance and operation-specific authorization. |
| User profile | The user information maintained by the marketplace, subject to validation and privacy rules. Phone and email are optional and private by default. |
| Owner | A registered user who owns a particular listing and is authorized to manage it. Ownership is contextual, not a global administrative role. |
| Renter | A registered user seeking or arranging rental of an item from an owner; for a rental confirmation, the specifically recorded renter. |
| Participant | One of the distinct recorded actors in an inquiry or rental confirmation, according to that record's context. |
| Administrator | A moderator or supermoderator acting with the explicit permission required for a particular administrative operation. The term describes authority for the operation and confers no additional role or permissions. |
| Moderator | A user assigned the administrative role `MODERATOR`, with authority limited to the applicable granted permissions. |
| Supermoderator | The single administrative role `SUPER_MODERATOR`, assigned exclusively to the project owner and bound to the verified Telegram user ID. No application-level appointment of an additional supermoderator, transfer, replacement or elevation is supported; domain and privacy rules still apply. |
| Project owner | The person responsible for project decisions and the sole supermoderator; distinct from the contextual owner of a rental listing. |
| Administrative permission | Explicit authority to perform a particular administrative operation, subject to resource and purpose restrictions. |
| Administrative sanction | An attributable administrative measure applied under the authorized abuse-handling policy; distinct from automatic rate limiting. |
| Warning | An administrative sanction communicating a violation or unacceptable conduct. |
| Automatic rate limit | A preventive control limiting the frequency or volume of operations; not an administrative sanction. |
| Temporary feature restriction | An administrative sanction restricting specified functionality for a limited time. |
| Account suspension | A temporary or permanent restriction of account access, not account deletion. A suspended user retains restricted access to safety and privacy reporting. |
| Consent | A recorded permission for a specified purpose; acceptance of terms and acknowledgment of privacy notices are distinct from authorization to disclose contact data. |
| Direct contact disclosure consent | Separate explicit consent permitting disclosure of approved contact information to other users. |
| Fallback contact | An optional email address or phone number voluntarily provided and authorized for alternative dispute decision communication; not public contact information by default. |

## 3. Listings, moderation and publications (FR-LST, FR-MOD, FR-PUB)

| Canonical term | Definition |
|---|---|
| Classified-listing marketplace | A peer-to-peer service for publishing and discovering rental offers and contacting other users. Booking, payment and transaction management are outside the product scope. |
| Item | A physical object offered for rental. An item is not the same concept as the listing that describes the offer. |
| Listing | An owner's offer to rent an item, including its description, price, rental terms, location and permitted contact information. |
| Draft listing | A listing saved before submission for moderation; it is not publicly discoverable. |
| Listing submission | A request to review a listing for publication. Submission is not approval. |
| Moderation | Authorized pre-publication review of listings and all three public review categories. The moderation capability also owns safety and privacy report handling, which is distinct from pre-moderation. |
| Moderation decision | An attributable approval or rejection of a submission, including required decision information. |
| Approval | A positive moderation decision. Approval alone does not guarantee current public visibility or successful Telegram publication. |
| Rejection | A negative moderation decision. Rejection of content is distinct from rejecting a rental confirmation. |
| Active listing | A listing whose activation state permits availability, subject to approval and other applicable visibility rules. Active does not by itself mean approved. |
| Publicly discoverable listing | A listing satisfying the public eligibility rule in LST-005. |
| Public listing eligibility | The authoritative condition under LST-005 requiring that the listing exists, is active, has valid approval of its current public content and has no administrative restriction preventing public access or new inquiries. It governs public discovery, details, publication and new inquiries. |
| Administrative visibility restriction | An authorized restriction preventing public availability of affected content independently of its approval or activation state. |
| Protective measure | An authorized temporary hiding of public content to address urgent safety or privacy risk before investigation is complete; report submission alone does not impose it. |
| Material edit | A change to owner-controlled public listing content requiring renewed moderation, or a substantive change to public review content governed by the review-specific version and dispute policies. Materiality and effects follow the owning feature; listing and review edit lifecycles are not interchangeable. |
| Unpublishing | A reversible owner or authorized administrator action that removes public eligibility and blocks new inquiries while preserving owner edit and republication access. |
| Republication | Restoration of public eligibility after an owner request, valid approval of current content, active status, and clearance of applicable administrative restrictions. |
| Permanent listing deletion | An owner-requested physical removal without restoration; no administrator may delete another user’s listing permanently. Historical links cannot expose it or start new inquiries. User reputation, existing confirmations and applicable dispute rights survive; existing reports and disputes are not terminated. |
| Telegram publication | An external Telegram channel message representing a listing and linking to its authoritative current representation. It is not the listing record itself. |
| Telegram channel reader | A person who may view public Telegram channel content without application registration, subject to Telegram channel access. Viewing listing details through the linked bot requires application registration, applicable acceptance and authorization under FR-ID. |
| Status comment | An official comment communicating a listing's current availability or moderation-related status in a linked Telegram discussion, where supported. |
| Publication synchronization | Updating external Telegram representations to reflect current marketplace state; this may fail independently of the business change. |

## 4. Discovery and geolocation (FR-SRC, FR-GEO, FR-SAV)

| Canonical term | Definition |
|---|---|
| Discovery | The business capability for finding eligible rental listings, including search, filtering and saved-search matching; not infrastructure service discovery. |
| Search criteria | The supported combination of filters used to find listings, including keyword, location, radius and rental price. |
| Keyword | User-provided text used to match listing titles or descriptions under the defined search policy. |
| Rental price | A finite, non-negative exact decimal amount in a specified currency for one selected rental-period unit. Zero is free rental; no business-defined maximum applies. Technical representation limits remain separate. |
| Currency | The monetary unit of a rental price; supported currencies are specified separately. |
| Rental-period unit | The single pricing unit, such as an hour or a day. It does not specify the duration of a rental. |
| Price range | Optional lower and upper rental-price bounds under SRC-005; zero is distinct from an omitted bound. Incompatible currencies or rental-period units are not directly comparable or automatically converted. |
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
| Contact information | Permitted details or a Telegram contact mechanism through which a renter may reach an owner, subject to consent and access rules. Authorization for fallback communication does not imply authorization for direct disclosure. |
| Direct contact | Communication using Telegram outside the marketplace's in-bot inquiry capability. The application cannot assume access to this conversation history. |
| Inquiry | A private in-bot message from a renter to the owner of an eligible listing, associated with the listing and its participants. |
| Reply | A response within an in-bot inquiry conversation, attributable to its authenticated sender and recipient. |
| Inquiry conversation | The associated persisted inquiry and replies accessible to authorized participants and purpose-limited authorized administrators in dispute or safety-report workflows. The exact threading and post-deletion access policies belong in the inquiry specification. |

## 6. Rental confirmation and disputes (FR-RNT, FR-DSP)

| Canonical term | Definition |
|---|---|
| Rental | An arrangement between an owner and a renter concerning use of an item. The MVP does not implement booking inventory, payment or settlement. |
| Rental confirmation | The marketplace record of participant claims and applicable decisions about completion of a rental, associated with a specific listing and distinct recorded owner and renter identities. An existing confirmation survives listing deletion; it is not independent proof of payment, handover or contract performance. |
| Rental reference | A system-generated identifier associated with a rental confirmation. Possessing the reference does not authorize an action. Initial issuance and participant binding remain open design questions. |
| Participant confirmation | An authenticated participant's own statement confirming rental completion. It does not represent the other participant's statement. |
| Confirmation method | The basis on which a rental-completion claim is currently recognized: unilateral, mutual, timeout-based or administrative. It is separate from dispute and review-moderation status. |
| Unilateral confirmation | Confirmation provided by one recorded participant without confirmation from the other. |
| Mutual confirmation | Confirmation provided independently by both recorded participants. |
| Timeout-based confirmation | The applicable automatic transition following an unanswered confirmation period, subject to eligibility conditions and the absence of an open rental-confirmation dispute. Silence is not mutual consent or independent verification. |
| Administrative confirmation | Confirmation resulting from an authorized administrator's decision. It must not be described as mutual confirmation. |
| Outstanding participant | The recorded participant whose response to a confirmation remains outstanding. |
| Confirmation reminder | A notification requesting a response from the outstanding participant under the rental-confirmation policy. |
| Dispute | A formal challenge to a rental confirmation or public review under FR-DSP. It is distinct from content moderation and safety and privacy reporting; it does not itself grant review eligibility. |
| Rental-confirmation dispute | A challenge by either recorded rental participant to a rental confirmation, subject to its own submission and resolution rules. |
| Ordinary public review dispute | A challenge by an eligible affected party to a public listing, owner reputation or renter reputation review. Opening it does not by itself hide the review, exclude its score or suspend automatic rental confirmation. |
| Affected party | A user with the relationship to the disputed review or listing required by the review-dispute eligibility policy. |
| Respondent | The user against whom a dispute is filed. Deletion of disputed content does not terminate the case or remove this association. |
| Review dispute appeal | A request to reconsider an ordinary public review dispute decision on the basis of new evidence or material error, subject to the version-specific limit and notification-based appeal window in DSP-011. |
| Content complaint | A noncanonical general expression for reporting content; use safety and privacy report for the approved reporting workflow, or ordinary public review dispute for a challenge under FR-DSP. No separate content-complaint lifecycle is implied. |
| Safety and privacy report | A report of a suspected violation concerning a user, listing, public review or private in-bot message, handled under FR-MOD independently of ordinary dispute deadlines. It requires a category and reason; evidence is optional. |
| Reporter | The user submitting a safety and privacy report; their identity, contacts and evidence are protected under the reporting policy. |
| Reported user | The user whose conduct or content is the subject of a safety and privacy report; not automatically entitled to the reporter’s identity or evidence. |
| Report priority | The critical, high or normal risk classification used to prioritize initial administrative review of safety and privacy reports; distinct from a decision that a violation occurred. |
| Initial review target | An operational target for beginning administrative review of a report or ordinary review dispute, not a guaranteed resolution deadline or automatic closure rule. |
| Open dispute | An unresolved dispute subject to its type-specific rules. Only an open rental-confirmation dispute suspends automatic rental confirmation; ordinary public review disputes do not automatically exclude ratings. |
| Dispute submission window | The period in which an eligible actor may initiate a dispute: 90 days after confirmation for rental-confirmation disputes (exact anchor unresolved), or 30 days from public publication of the applicable review version for ordinary review disputes. Detailed boundaries follow FR-DSP. |
| Review dispute appeal window | The approved 14-day period from notification of the ordinary review dispute decision; a failed delivery attempt does not establish its start. Exact notification evidence and all-channel-failure handling remain open. |
| Dispute evidence | Relevant available information, statements or voluntarily supplied material considered by authorized administrators in a dispute. |
| Dispute resolution | An authorized administrative decision on a rental-confirmation or ordinary public review dispute, distinct from content moderation and safety-report decisions. |
| Rejected rental confirmation | A claim rejected through the applicable administrative decision. Rejection is not by itself a finding of fraud. |
| Audit record | An attributable record of a significant business or administrative decision, including the actor, time and required decision information. It is distinct from operational logging. |

## 7. Reviews and ratings (FR-REV)

| Canonical term | Definition |
|---|---|
| Review | A user’s integer rating and text in one of four categories: owner reputation, renter reputation, listing review, or private bot feedback. Self-reviews are prohibited. |
| Public review | A review in the listing, owner reputation or renter reputation category, subject to eligibility, pre-moderation and public visibility policies. In-bot reads require the applicable registration, acceptance and authorization under FR-ID. |
| Owner reputation | Reviews and rating of a user in their contextual role as owner. Independent of renter reputation and listing ratings, and preserved after listing deletion. |
| Renter reputation | Reviews and rating of a user in their contextual role as renter. Independent of owner reputation and listing ratings, and preserved after listing deletion. |
| Listing review | A review by an eligible renter associated with a particular listing and its supporting rental confirmation. |
| Private bot feedback | A review of the bot. Access is limited to authorized administrators and its author, each within their permitted operations. It does not contribute to owner reputation, renter reputation, or listing ratings. |
| Review author | The user who created the review and the only actor who may edit it when eligible under REV-005. Authors and explicitly authorized administrators may delete reviews under the applicable rules. |
| Review version | A distinguishable version of a review’s content used to identify what was approved and disputed. Publication of materially edited content renews ordinary dispute eligibility; minor edits do not. Exact materiality and storage representation remain open. |
| Review eligibility | The business conditions governing whether a user may submit or retain a review in the applicable category. Eligibility does not equal content approval. |
| Rating | The integer score in a review, from 1 through 5. It is not a confirmation method or trust score. |
| Listing rating | The equal-weight arithmetic mean of qualifying scores from reviews of a specific listing under REV-008. An open rental-confirmation dispute excludes the affected listing review; an ordinary review dispute alone does not. Owner and renter reputation formulas remain separate and unresolved. |
| Rating contribution | A qualifying review score included in its applicable aggregate. Public visibility and contribution are separate conditions. |
| Administrative rating exclusion | An authorized decision on established grounds to exclude an affected review score from its aggregate under FR-DSP and FR-REV; not an automatic consequence of opening an ordinary review dispute. |
| Review moderation | Authorized content review deciding whether a public review may be published, independent of rental-confirmation decisions. |
| Published review | A public review that has passed applicable publication requirements and is publicly visible. |
| Confirmation label | The public indication of the applicable rental confirmation method associated with a listing review. |
| Dispute indicator | The public indication of an open rental-confirmation dispute affecting an already published listing review. That review remains visible with its score excluded from the listing rating, subject to independent moderation and deletion rules. |

## 8. Notifications (FR-NTF)

| Canonical term | Definition |
|---|---|
| Notification | An intended communication to a user about an applicable marketplace event or reminder. It is distinct from the business event and from an individual delivery attempt. |
| Notification intent | The durable representation of the need to notify a recipient, subject to applicable eligibility and subscription rules. |
| Recipient | The user to whom an inquiry, reply or notification is addressed, according to its context. |
| Delivery attempt | An individual attempt to communicate a notification. Telegram attempts are handled by Notification Service. Approved manual dispute-decision fallback attempts are recorded in Marketplace. |
| Acknowledged delivery | For Telegram, a send accepted by its API, evidenced by a successful response. It does not establish receipt or reading by the user. |
| Unknown delivery outcome | A situation in which the application cannot establish whether an external delivery attempt was accepted; neither definite failure nor successful notification is established by ambiguity alone. |
| Duplicate notification | More than one external notification for the same intended communication. Internal deduplication reduces this risk but does not guarantee exactly-once Telegram sends. |
| Opt-in / opt-out | A user’s choice to enable or disable a notification category where the applicable policy permits it. |
| Fallback notification | Manual communication of a dispute decision by an explicitly authorized administrator after a qualifying Telegram failure, using an available authorized fallback contact. Marketplace audits contact access and the attempt outcome. Exact activation, channel priority and sufficient notification evidence remain open. |
| Decision notification | Communication of an administrative dispute decision to its intended recipient. It is distinct from decision creation and delivery attempts; the applicable evidence for starting an appeal window remains governed by FR-DSP and FR-NTF. |

## 9. Terminology boundaries

- Prefer **listing** over advertisement, ad, product or post when referring to the marketplace offer. Use **Telegram publication** for the external message and **item** for the physical object.
- Prefer **owner** and **renter** over seller and buyer. Do not imply that the marketplace sells items.
- Prefer **rental confirmation** and **rental reference** over order and order number for the MVP confirmation capability. A confirmation is not a booking, purchase or payment transaction.
- Distinguish listing activation, moderation approval, public visibility and Telegram publication state. These are not interchangeable.
- Distinguish confirmation method, rental-confirmation dispute, ordinary public review dispute, safety and privacy report, and review moderation. Do not collapse them into one combined business status.
- Distinguish administrative roles, explicit permissions, administrative sanctions, preventive rate limits and protective visibility measures. None grants unrestricted access.
- Distinguish contact disclosure consent from authorization to use fallback contacts; neither establishes identity.
- For public reviews, distinguish eligibility, approval of a content version, public visibility, deletion and rating contribution. A visible listing review may be excluded from the listing rating. A dispute or report can survive deletion of its target; historical context is not restored public content.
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
| Rental-confirmation dispute | Спор о подтверждении аренды |
| Ordinary public review dispute | Спор об отзыве |
| Review dispute appeal | Апелляция по спору об отзыве |
| Safety and privacy report | Жалоба на нарушение безопасности или конфиденциальности |
| Open dispute | Открыт спор |
| Listing review | Отзыв об объявлении |
| Private bot feedback | Отзыв о боте |
| Listing rating | Рейтинг объявления |
| Notification | Уведомление |
| Fallback notification | Резервное уведомление |
| Moderator | Модератор |
| Supermoderator | Супермодератор |
| Warning | Предупреждение |
| Temporary feature restriction | Временное ограничение функций |
| Account suspension | Блокировка аккаунта |
| Owner reputation | Репутация владельца |
| Renter reputation | Репутация арендатора |

## 11. Ownership and references

- The [main technical specification](REQUIREMENTS.md) owns product scope and top-level requirements; its feature identifiers are used throughout this glossary.
- Detailed feature specifications under `specifications/` own business policies, state transitions, validation, permissions and acceptance criteria. Their canonical paths are indexed in the main specification.
- [OPEN_QUESTIONS.md](OPEN_QUESTIONS.md) is the authoritative register of unresolved business decisions. Do not use this glossary to settle those decisions.
- `../architecture/CONTEXT_MAP.md` and `../architecture/DOMAIN_MODEL.md` own strategic and tactical DDD design. The glossary does not assign aggregate or service boundaries.

Technical infrastructure terms such as Transactional Outbox, RabbitMQ, DAL, integration event, publisher confirmation and consumer acknowledgement belong in architecture or engineering documentation unless their business-facing meaning requires a domain definition.

Review glossary changes alongside affected requirements, feature specifications, domain models, contracts and tests. Add new terms only when they clarify a real concept. No implementation status is asserted by this document.

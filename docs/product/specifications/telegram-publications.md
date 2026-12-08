# Feature Specification — Telegram Publications

**Project:** `Python_Bot_FinalProject_Musaelian`\
**Parent requirement:** FR-PUB\
**Related requirements:** FR-ID, FR-LST, FR-MOD, FR-SRC, FR-INQ, FR-NTF; NFR-01–08; AC-08, AC-09, AC-12\
**Version:** 0.2\
**Date:** 2026-12-07\
**Status:** Requirements baseline reflecting owner-approved decisions; unresolved policies remain explicitly open.

## 1. Purpose and scope

Represent marketplace listings satisfying LST-005 in the configured Telegram channel and direct readers to their authoritative current listing. Synchronize external representations when listings become unavailable, require renewed moderation or become eligible again. Support linked discussion comments where Telegram permits and make synchronization failures recoverable and visible to administrators.

This specification owns publication eligibility, external representation lifecycle, status communication and observable synchronization behavior. [Listings](listings.md) owns authoritative listing state; [Moderation](moderation.md) owns approval; [Notifications](notifications.md) owns private user notification delivery. Architecture documents own service placement of the publication worker, integration contracts, persistence and retry mechanisms. Use [GLOSSARY.md](../GLOSSARY.md) for terminology.

A Telegram publication is not a listing record. Historical Telegram content may remain accessible even after the corresponding listing becomes unavailable. The system must not promise that it can remove all copies, force readers to refresh old content or guarantee discussion-thread pinning.

## 2. Actors and permissions

- **Telegram channel reader:** may view public channel content subject to Telegram channel access without application registration. Following a listing link into the bot invokes the registration, acceptance and authorization checks in PUB-006.
- **Listing owner:** manages their own listing through authorized marketplace operations; cannot directly publish unapproved content or bypass moderation by editing a channel message through the bot.
- **Moderator:** approves or rejects eligible submissions and may unpublish or restrict listings within explicitly granted permissions under FR-MOD. Moderation authority is not automatically permission to perform arbitrary channel operations or permanently delete another user's listing, including for the SUPER_MODERATOR role.
- **Marketplace Service:** determines authoritative public eligibility and required publication synchronization intent from committed business state.
- **Authorized publication worker:** performs only permitted external operations against configured Telegram resources. It cannot change listing eligibility or moderation decisions because an external operation succeeded or failed. Exact service placement and contracts remain a design decision.
- **Authorized administrator:** can inspect synchronization failures and relevant operational evidence. Manual retry, replacement or repair actions require an approved recovery and authorization policy.

## 3. Detailed requirements and invariants

### PUB-001 — Initial publication eligibility

Publish a listing initially only when all conditions of LST-005 hold: the listing exists, is active, has valid approval of its current public content, and is not subject to an administrative restriction preventing public access or new inquiries. Draft, pending, rejected, inactive, approval-invalidated, administratively restricted and permanently deleted listings are ineligible. Approval of an old revision must not authorize publication of newer unapproved content. Apply MOD-003 and MOD-013 to moderation and protective restrictions.

Publication intent shall originate from committed eligible business state. Delayed, repeated or stale events must not bypass eligibility checks. Revalidate the current authoritative listing before attempting an initial publication, using the approved inter-service contract. Do not use a channel post or Telegram callback as proof of approval.

Eligibility changes can race with an external API request; no database transaction can atomically include Telegram. When an operation already in flight succeeds against a now-outdated state, retain evidence and synchronize toward the current state rather than reversing the business change. The exact concurrency protocol belongs to OQ-034, OQ-035 and OQ-037.

### PUB-002 — Publication content and authoritative link

Each publication shall provide a link to the authoritative current listing. The link must identify the intended listing without conveying ownership, moderator privileges or consent to disclose private information. The link opens the bot entry flow under PUB-006. Public channel content remains accessible without application registration, subject to Telegram channel access.

Only approved public content may be included when representing an eligible listing as available. Public location and contact disclosure must respect FR-GEO, FR-INQ, consent and privacy requirements. Optional contact information supplied for fallback notifications does not authorize public disclosure. Do not publish precise private coordinates, internal rejection reasons, private inquiry messages, dispute or report evidence, private reporter identities, secrets or unapproved content.

Use Russian for user-facing publication and availability text. The precise layout, media, price presentation, contact representation and deep-link encoding remain OQ-029 and OQ-034. If a price is displayed, it must accurately represent the approved exact amount, currency and rental-period unit under LST-003, including zero-price offers; do not convert currencies or periods or present a transaction total. Full listing posts versus concise posts linking to the bot are design candidates, not accepted defaults.

### PUB-003 — Linked discussion and official status comments

Enable discussion comments through a linked Telegram group where supported by the configured channel and available permissions. Associate an official status comment with the correct publication and listing, so readers can distinguish the bot's availability notice from ordinary discussion messages.

When a previously published listing becomes unavailable or requires renewed moderation, post an official status comment in its associated discussion where possible. Pin that comment only when the actual Telegram capability and configured permissions support the intended behavior. Do not assume that a general group pin is equivalent to a pin within an individual channel post's discussion thread.

The system must not pin or edit an unrelated discussion message as a fallback. If the operation is unsupported, denied or cannot be safely associated with the intended discussion, record the limitation and apply the approved fallback. The exact fallback and the scope of pinning require OQ-039 evidence; comment content and lifecycle remain OQ-029.

Ordinary participant comments do not change listing state, constitute an in-bot inquiry, prove that a rental occurred or authorize a review. Discussion moderation beyond the marketplace's official status operations is not defined by this feature.

### PUB-004 — Loss of public eligibility and permanent deletion

Any committed loss of public eligibility under LST-005, including unpublishing, permanent listing deletion, a material edit requiring renewed moderation, invalidation of approval or an applicable administrative restriction, shall immediately block public discovery, public listing details and new inquiries (FR-LST, FR-MOD and FR-INQ). These business effects are independent of Telegram synchronization. An authorized temporary protective measure restricting public listing visibility has the same eligibility effect. Submitting a safety or privacy report alone does not impose a restriction or change publication eligibility. The effects of account-level sanctions on existing listings remain open under FR-ID; do not infer automatic unpublishing from account suspension.

For a previously published listing that loses eligibility, record required synchronization intent atomically with the business change and asynchronously update the original publication to communicate unavailability where possible. Post the official status comment and attempt supported pinning according to PUB-003. Where a protective measure requires hiding sensitive or restricted content, synchronize the external representation toward that restriction using supported operations and the approved fallback policy; an availability notice alone does not remove existing sensitive content. Public status communication must not disclose private report information or present a temporary measure as a final finding of a violation. Do not publish changed unapproved content or continue exposing an old approved revision through the authoritative public listing as a fallback during renewed moderation.

If Telegram cannot edit or delete a message, historical content may remain visible. Apply PUB-006 when handling the authoritative link and return the current unavailable state without exposing restricted details. External failures must leave committed unpublishing, deletion and restrictions intact and preserve renewed moderation requirements. Preserve recoverable synchronization work or expose unresolved failures to authorized administrators under PUB-009.

After permanent owner-requested deletion under LST-011, update the existing publication where supported to indicate in Russian that the listing has been deleted and disable its new-inquiry entry points. Authoritative new-inquiry entry points are blocked at commit, regardless of whether external controls can be removed. Stale links and callbacks must not expose the deleted listing or start inquiries, including while synchronization is pending or unavailable. The exact wording, fallback if editing fails, and treatment of historical media and contact information remain OQ-029 and OQ-031. No guaranteed deletion window or editing capability is specified here without verification under OQ-039.

### PUB-005 — Republication and later approval

When a listing regains public eligibility under LST-005, synchronize existing external representations where possible. This includes republication of unchanged content with valid approval, approval of changed content and removal of a restriction by an appropriately authorized actor when all other eligibility conditions hold (LST-008, MOD-003 and MOD-013). Editing, approval, activation or clearing a restriction alone does not override the remaining conditions. Revalidate current eligibility before making an available representation public. A deleted listing cannot be republished.

Prefer synchronization of the existing publication rather than blindly creating a new message on every republication, approval or repeated event. Republication does not itself authorize duplicate publications or repeated saved-search notifications; FR-SAV owns matching alert eligibility.

The handling of old unavailable comments, unpinning, replacement notices and replacement publications when editing is impossible remains OQ-029. No automatic deletion or unconditional repost policy is approved. If a listing becomes unavailable again before the operation executes, reconcile to current state instead of restoring obsolete availability.

### PUB-006 — Stale publication links and callbacks

For a channel deep link into the bot, establish trusted Telegram identity under ID-001. If application registration or applicable terms acceptance and privacy notice acknowledgment are incomplete, guide the user through the required steps under ID-002 and ID-004 before showing any in-bot listing details. Once complete, revalidate current LST-005 eligibility and applicable authorization under ID-006 before returning the requested details.

Resolve public listing links and callbacks through current marketplace authorization and visibility rules every time they are used. Do not return cached public content merely because a historical Telegram publication was once approved. Old links must not disclose details of any listing failing LST-005, including an otherwise approved active but administratively restricted listing, or allow a new inquiry to bypass FR-INQ. Revalidate applicable actor permissions independently of listing eligibility. Apply separate direct-contact disclosure consent when disclosing contact details under FR-INQ.

Treat missing, invalid or tampered identifiers as invalid or unavailable requests using safe Russian user-facing responses. Avoid leaking private resource existence or moderation information to unauthorized users. The exact link encoding and unavailable-response presentation remain OQ-029 and OQ-034.

### PUB-007 — Durable synchronization intent and external identity

Persist required outbound publication intent atomically with the originating business change under NFR-02 and the accepted PostgreSQL Transactional Outbox + RabbitMQ architecture. Do not lose committed synchronization work merely because a process or broker is unavailable. Failed business transactions must not produce committed success intent.

Maintain a durable, unambiguous association between the listing and acknowledged external representations, with sufficient identity to target the correct configured channel message and associated discussion operations. Preserve sufficient permitted external identity and historical correlation after permanent listing deletion to reconcile the existing publication without restoring the listing. Retention and deletion of that data remain governed by OQ-029 and OQ-031. Telegram chat/message identifiers are candidate integration fields; the exact persistence owner, schema, operation keys and thread correlation mechanism belong to OQ-033–035 and OQ-037.

Track whether a representation is synchronized, requires further work or has an unresolved failure. These are observable conditions, not a prescribed database enum. Internal event processing success, broker acknowledgement and Telegram API acceptance are distinct facts. External synchronization is not an authoritative business-state transition.

### PUB-008 — Repeated, concurrent and out-of-order operations

Prevent duplicate internal publication work for the same logical operation. Repeated approvals, retried events and concurrent processing must not intentionally create extra channel publications or status comments. An older event must not override newer authoritative listing eligibility or a newer approved revision.

Coordinate competing operations for the same representation and revalidate the desired state. If an outdated external operation succeeds while a newer one is pending, preserve enough evidence to reconcile toward current state. Exact versioning, deduplication, serialization and recovery mechanisms belong to OQ-034, OQ-035 and OQ-037.

If a Telegram send result is lost, the message may have been created without a recorded identifier. Do not claim exactly-once external publishing or invent an identifier. The accepted MVP duplicate-risk policy in FR-NTF explicitly concerns notifications; applying the same automatic retry policy to ambiguous channel posts or comments requires approval under OQ-029/OQ-028. Record uncertainty and use the approved recovery procedure, not an unconditional repost.

### PUB-009 — Failure handling and administrative visibility

Track synchronization failures, retry recoverable errors within an approved bounded policy and expose permanent failures to authorized administrators. Distinguish at least known acceptance, known failure and unknown outcome in operational evidence. A failure of one external operation must not erase evidence of another successful operation for the same listing.

Examples of failures to account for include missing channel permissions, unavailable or incorrectly linked discussion resources, missing external messages, transport interruption and Telegram throttling. Failure classification must reflect actual provider responses and verified capabilities, not hardcoded assumptions about untested API behavior.

The retry limits, backoff, partial-success recovery, manual repair and replacement policies are unresolved (OQ-028, OQ-029, OQ-035, OQ-038–039). Record unsupported pinning as unavailable and apply the approved fallback within the retry budget. Acknowledged operations shall not be repeated solely because it is unknown whether users saw them.

### PUB-010 — Security, privacy and observability

Restrict destination channels and discussion resources to trusted configuration. Resolve targets from authorized publication records, not arbitrary user-supplied chat or message identifiers. Apply least privilege to bot credentials and administrator actions. Validate and safely render user-controlled text, media and links; do not permit markup to impersonate official status messages.

Protect precise locations, contact details without consent, participant and reporter identities where private, dispute and safety-report evidence, internal moderation notes and credentials. Store and log only necessary operational information. Record attributable administrative repair decisions under NFR-04; keep audit records separate from operational diagnostics.

Use standard Python logging only. Operational evidence should correlate listing identity, logical operation, external target (where permitted), outcome and retry/repair state. Exact metric names, retention periods and alert thresholds belong to the engineering and operations documents. No quantitative synchronization SLA has been approved.

## 4. Business workflows

### 4.1. Initial publication

1. A committed business transition makes the listing eligible under every condition of LST-005. Approval alone is insufficient.
2. The Marketplace Service commits the business change and required publication intent together.
3. The publication worker receives or recovers the intent and revalidates current eligibility.
4. If still eligible, it renders approved public content and the authoritative link, then attempts publication in the configured channel.
5. Record acknowledgement and external identity, or the known/unknown failure outcome. Recover interrupted work under the approved policy.

### 4.2. Loss of public eligibility

1. An authorized business operation commits loss of eligibility under LST-005 and the required synchronization intent for an existing representation, including when a protective restriction takes effect.
2. Public discovery, details and new inquiries immediately obey the unavailable state; no Telegram acknowledgement is required for this effect.
3. Attempt to update the original publication and add an official status comment in the associated discussion where possible. Apply PUB-004 for protective restrictions and permanent deletion; communicate status without disclosing private case information.
4. Attempt pinning only if supported and authorized for the intended discussion. Record each outcome independently.
5. After the applicable registration and acceptance checks, old publication links resolve to current unavailable behavior under PUB-006. Retry or escalate failed external operations according to the approved policy.

### 4.3. Restoration of public eligibility

1. The Marketplace Service validates all conditions of LST-005 and commits the eligible change with required synchronization intent. A restriction may be removed only by an authorized action.
2. The worker revalidates current state and attempts to synchronize the existing external representation.
3. Apply the approved status-comment cleanup or replacement policy; do not automatically repost or duplicate alerts.
4. Record synchronization outcome and reconcile failures without changing marketplace eligibility.

## 5. Telegram capability verification gate

OQ-039 requires controlled evidence before promising external operations. Use authorized test channel/discussion resources and test credentials only; no live channel modifications without explicit permission. Verify against the actual supported API/library version and bot permissions.

The verification should cover:

- Initial channel publication and recording of its returned identifiers.
- Editing the bot's publication, including representative older messages and supported content types.
- Correct association of a linked discussion with a specific channel publication and official comment.
- Pinning in the intended discussion, distinguishing per-thread behavior from general group pinning, and unpinning where applicable.
- Missing permissions, absent linked discussions, deleted messages and unsupported operations; confirm safe fallback and operational visibility.
- Republication synchronization, administrative-restriction synchronization and stale-link protection independently of external operation success.

Record the observed result, relevant configuration and limitations without exposing credentials or private channel content. Mocked adapter tests alone do not establish real Telegram capability. The exact fallback remains subject to the evidence and owner-approved policy. Do not infer guaranteed edit/delete time limits from this specification.

## 6. Acceptance criteria

These scenarios refine AC-08 and support AC-09 and AC-12. AC-13 is a related policy dependency, not direct acceptance coverage in this specification: account-level sanction effects on existing listings and publications remain open under FR-ID and OQ-045. Scenarios involving unresolved policies are conditional until the owner approves the missing rule. They do not establish a default implementation. These criteria are requirements for future verification, not executed tests.

| ID / requirement | Scenario | Expected behavior |
|---|---|---|
| AC-PUB-01 / PUB-001,002 | Publish a listing satisfying all LST-005 conditions. | Approved public representation and authoritative link are produced; acknowledgement is associated with the correct listing. |
| AC-PUB-02 / PUB-001 | Process initial publication for a draft, rejected, pending, inactive, approval-invalidated, restricted or permanently deleted listing. | No initial publication of ineligible content. |
| AC-PUB-03 / PUB-001,008 | A queued approval becomes stale before publication. | Newer unapproved or unavailable content is not published; stale intent is handled safely. |
| AC-PUB-04 / PUB-003,004 | Unpublish a published listing with editable post and supported discussion. | Authoritative visibility removed immediately; original post updated and official status comment posted, with pinning when verified and permitted. |
| AC-PUB-05 / PUB-004,009 | External edit or deletion is unavailable after unpublishing. | Listing remains unavailable, stale link is safe, failure recorded; approved fallback applied. |
| AC-PUB-06 / PUB-003,009 | Linked group or intended pin operation is unavailable. | No unrelated message pinned; limitation recorded and approved fallback applied without unbounded retries. |
| AC-PUB-07 / PUB-004,006 | Materially edit an approved listing. | Current public details and new inquiries blocked pending renewed approval; external unavailability synchronization requested. |
| AC-PUB-08 / PUB-005 | Republish unchanged listing with valid approval and no applicable restriction. | Existing representation synchronized where possible; no automatic duplicate publication or alert. |
| AC-PUB-09 / PUB-005,008 | Approve changed content or process an older availability event after a newer unavailable state. | Only current eligible approved content is restored; obsolete events cannot determine authoritative eligibility. |
| AC-PUB-10 / PUB-006 | A registered user with current required acceptance follows a historical link after unpublishing, approval invalidation, an administrative restriction or permanent deletion. | Return the current unavailable response. Withhold restricted details and prevent new inquiry bypass. |
| AC-PUB-11 / PUB-006,010 | Submit forged listing, channel or message identifiers or unauthorized administrative actions. | No unauthorized access or external operation. |
| AC-PUB-12 / PUB-007 | Roll back a business change or fail after commit before event publication. | No success intent from rollback; committed required work recoverable. |
| AC-PUB-13 / PUB-007,008 | Redeliver or concurrently process the same logical publication operation. | No duplicate internal effect; known external results are retained. |
| AC-PUB-14 / PUB-008,009 | Telegram send outcome is ambiguous or process fails before acknowledgement is saved. | Unknown outcome retained or recovered; approved recovery policy applied; no exactly-once claim or blind repost. |
| AC-PUB-15 / PUB-009 | One operation succeeds and another fails; retry budget is exhausted or failure is permanent. | Partial success retained, remaining work handled according to policy, permanent failure visible to administrators. |
| AC-PUB-16 / PUB-002,010 | Publication includes user-controlled markup or private contact/location data without consent. | Only authorized public content rendered safely; no private disclosure or secret leakage. |
| AC-PUB-17 / PUB-003,009 | Exercise actual linked-discussion comment and pin behavior with authorized test resources. | Observed capability and fallback documented; no unsupported per-thread pinning guarantee. |
| AC-PUB-18 / PUB-004,006,007,009 | Owner permanently deletes a published listing | Update the existing publication where supported to indicate deletion and disable external new-inquiry entry points. Historical links and callbacks cannot expose the listing or start inquiries from the moment of commit, even if the external update fails. Record failure and retain recoverable update intent or surface the approved fallback. |
| AC-PUB-19 / PUB-001,003,004,006,007,009 | An authorized moderator applies a temporary protective visibility restriction to a published, otherwise eligible listing; Telegram synchronization is delayed or fails. | Public discovery, details and new inquiries are blocked at commit; durable external synchronization intent persists. External updates attempt to reflect the restriction without disclosing private report information; unresolved failures remain visible to authorized administrators. |
| AC-PUB-20 / PUB-004,005,008 | A report is submitted without an authorized restriction; a restriction is later imposed and then removed. Process stale availability events throughout. | Report submission alone does not alter publication eligibility. Restriction blocks availability; restoration is allowed only after authorized removal and satisfaction of every LST-005 condition. Stale events cannot override current eligibility. |
| AC-PUB-21 / PUB-002,010 | An eligible listing offers free rental or a nonzero exact per-unit price; private fallback contact information exists. | If price is displayed, show its exact approved amount and applicable currency and period, including zero, without conversion. Do not disclose fallback-only contacts or other restricted information. |
| AC-PUB-22 / PUB-002, PUB-006, ID-002, ID-004, ID-006 | An unregistered Telegram user with channel access views a public post and follows its link. Compare completion of registration and required acceptance while the listing remains eligible and the actor authorized with a change in eligibility or authorization during registration. | Channel content is available without application registration. The bot guides the user through registration and required acceptance before returning any in-bot details. It revalidates LST-005 and applicable authorization after completion and returns details only when both checks pass. |

## 7. Unresolved decisions and implementation gates

Refer to [OPEN_QUESTIONS.md](../OPEN_QUESTIONS.md) for the authoritative register.

- **OQ-029:** channel content and media, link/status wording, comment lifecycle, republication synchronization, replacement-post criteria, and supported external hiding and fallback behavior for protective restrictions. Ambiguous channel-send recovery and official comment deduplication are proposed additional clarifications, not approved publication policies.
- **OQ-039 (NEEDS_EVIDENCE):** actual Telegram editing, linked-discussion association, pin/unpin capabilities, permissions and fallback behavior. No live test has been performed in preparing this document.
- **OQ-028, OQ-035, OQ-038:** bounded retry/recovery policy, event processing and observability; FR-NTF's accepted duplicate-risk policy does not by itself resolve ambiguous publication sends.
- **OQ-033–034, OQ-037:** worker/service ownership, contracts, representation identity and persistence, versioning, ordering and concurrency control. Do not introduce a fourth service without an approved architectural decision.
- **OQ-002, OQ-004, OQ-012, OQ-030–032:** restriction-removal permissions, unresolved monetary presentation details, contact disclosure, abuse-control limits, retention and quantitative operational targets; applicable feature and engineering documents remain authoritative.
- **OQ-045:** account-sanction effects on listings and their existing publications under FR-ID and FR-LST.
- **OQ-046:** lifting listing-level protective measures under FR-MOD. PUB-005 applies to synchronization after authoritative republication. External capability and fallback remain under OQ-029 and OQ-039.

The accepted business rules can be tested through ports and fake external adapters before production integration. Resolve only the decisions required by each approved implementation task. Do not treat unverified provider capabilities or example implementation choices as requirements.

## 8. Out of scope and related documents

Out of scope: guaranteed deletion of all historical or forwarded Telegram content; guaranteed per-thread pinning; exactly-once external sends; read receipts; automated rental confirmation based on channel comments; general-purpose channel administration or advertising campaigns; direct payments or booking management.

- [Main Technical Specification](../REQUIREMENTS.md) — FR-PUB; AC-08 (primary), AC-09 and AC-12 (supporting), and related NFRs. AC-13 is a policy dependency under FR-ID and OQ-045, not a direct acceptance claim.
- [Glossary](../GLOSSARY.md), [Open Questions](../OPEN_QUESTIONS.md).
- [Identity and Access](identity-and-access.md), [Listings](listings.md), [Moderation](moderation.md), [Listing Search](listing-search.md), [Geolocation](geolocation.md), [Inquiries](inquiries.md), [Saved Searches](saved-searches.md), [Notifications](notifications.md).

Related technical references: `docs/architecture/SYSTEM_ARCHITECTURE.md`, `docs/architecture/DATA_ARCHITECTURE.md`, `docs/architecture/INTEGRATION_CONTRACTS.md`, `docs/architecture/decisions/ADR-002-outbox-and-rabbitmq.md`, `docs/engineering/SECURITY_STANDARDS.md`, `docs/engineering/LOGGING_STANDARDS.md`, `docs/operations/RECOVERY.md`. Repository availability and approval status of the referenced technical documents must be checked when needed.

# Feature Specification — Dispute Resolution

**Project:** `Python_Bot_FinalProject_Musaelian`\
**Parent requirement:** FR-DSP\
**Related requirements:** FR-ID, FR-LST, FR-INQ, FR-RNT, FR-REV, FR-MOD, FR-NTF; NFR-01–06, NFR-08; AC-06, AC-07, AC-09, AC-11, AC-12, AC-13\
**Version:** 0.2\
**Date:** 2026-12-07\
**Status:** Requirements baseline reflecting owner-approved decisions; unresolved policies remain explicitly open.

## 1. Purpose and scope

Allow either recorded rental participant to challenge a rental confirmation and request an authorized administrative decision. Prevent a participant's refusal to respond from making dispute resolution impossible. Allow eligible affected parties to dispute public reviews under a separate procedure. Preserve the distinction between participant statements, timeout-based confirmation, administrative decisions and review-content moderation.

A rental-confirmation dispute concerns a specific rental confirmation; an ordinary public review dispute concerns a specific review and its published content version. Neither is a general complaint against the bot. Safety and privacy reports follow FR-MOD independently of ordinary dispute deadlines. The system supports administrative assessment of available information; it does not independently verify physical handover, payment, legal liability or fraud, and it does not provide legal arbitration or payment refunds.

This specification owns dispute submission eligibility, case lifecycle, evidence handling and administrative resolution for both dispute types. FR-RNT owns confirmation methods and transitions; FR-REV owns review eligibility, public labels and rating computation; FR-MOD owns content moderation and safety/privacy reports; FR-NTF owns delivery. Use [GLOSSARY.md](../GLOSSARY.md) terminology.

## 2. Actors and permissions

| Actor | Permitted responsibility |
|---|---|
| Recorded owner | Open a dispute concerning their own rental confirmation and participate in its resolution. |
| Recorded renter | Open a dispute concerning their own rental confirmation and participate in its resolution, including when the owner refuses to confirm. |
| Affected party | Dispute an eligible public review affecting them or their own listing, subject to DSP-010–011. |
| Public review author | Participate in resolution of a dispute concerning their review; retain author-specific rights under FR-REV. |
| Administrator with the applicable dispute permission | Inspect relevant case information, request additional evidence and issue an attributable decision within the explicit permissions for that dispute type under ID-007. |
| System worker | Process authorized notification intents and scheduled work; cannot make an administrative decision or fabricate evidence. |
| Other users and unauthorized moderators | No access to private cases or evidence and no authority to decide a dispute. |

Verify authenticated identity and resource-specific authorization at the application boundary for every protected operation. A rental reference, a Telegram callback, or a generic administrative/moderation role alone does not grant access. Apply FR-ID administrative permission and sanction rules, including the single SUPER_MODERATOR role. No role bypasses purpose-limited evidence access, domain invariants or owner-exclusive operations. Exact permission granularity and participant access to case evidence remain OQ-002 and OQ-020.

## 3. Business requirements and invariants

### DSP-001 — Rental dispute identity and submission

Associate a dispute with its authoritative rental confirmation and the authenticated participant opening it. Both the recorded owner and renter shall be eligible to initiate a dispute, subject to the approved submission window and lifecycle rules. This includes the case of a participant withholding confirmation and the case of an already timeout-confirmed rental.

Record the initiating actor, respondent (the other recorded participant), associated confirmation, submitted reason or statement, and timezone-aware UTC submission time. The requirement to represent a participant's disagreement does not prescribe a free-text minimum, category taxonomy, attachment requirement or form layout; these are proposed clarifications under OQ-018 and OQ-020.

Do not create a dispute or expose unrelated rental information for a nonparticipant. Repeated requests and concurrent submissions must not produce unintended duplicate logical effects. Whether another dispute is legitimate, rather than a retry of the same request, depends on OQ-018.

### DSP-002 — Rental dispute submission window

The approved dispute submission window is **90 days after confirmation**. Do not require mutual confirmation before a participant can report disagreement with a unilateral claim. A timeout-based confirmation does not eliminate the right to dispute within the applicable window.

OQ-017 remains unresolved: the exact timestamp anchoring the 90 days, whether subsequent confirmation-method changes restart the window, and whether the deadline boundary is inclusive or exclusive. A fixed first-confirmation timestamp with no reset is a previously proposed option, not an approved rule. Do not implement a deadline calculation based on this option without approval.

Evaluate time eligibility using authoritative server-side UTC time, not client timestamps or notification delivery/read times. The 90-day window concerns opening a dispute; it is not an approved deadline for an administrator to resolve an existing case. No rental-dispute-specific administrator response target or case auto-closure duration has been accepted. DSP-011 defines the separate initial review target for public review disputes.

### DSP-003 — Explicit open-dispute state

Record an explicit open-dispute state once a valid dispute is accepted. Maintain dispute type, lifecycle, administrative outcome, rental confirmation method and review moderation as distinct concepts. Opening a dispute must not fabricate, erase or replace a participant's own confirmation statement.

A dispute remains subject to the open-dispute rules while it is unresolved, including while an administrator examines the case or requests additional evidence. Exact named states, withdrawal, reopening and multiple historical rental cases per confirmation remain subject to OQ-018. Public review dispute and appeal limits follow DSP-010–011; do not extend them to rental disputes. Do not introduce a terminal outcome solely because a timer or notification expired.

### DSP-004 — Effect on rental confirmation

An open rental-confirmation dispute shall suspend automatic confirmation under FR-RNT. Ordinary review disputes and safety/privacy reports do not themselves suspend automatic confirmation. A scheduled transition must revalidate the authoritative dispute and confirmation state before making a change, including after a retry or process restart.

Preserve participant statements and the actual confirmation method while the dispute is investigated. Do not label a case as mutually confirmed merely because it has been disputed or reviewed by an administrator.

If the 14-day deadline elapses while a dispute is open, the behavior after withdrawal or resolution remains OQ-015. Late confirmations and their effect on an administrative outcome remain OQ-016. Reminder behavior during a dispute also remains an open clarification under FR-RNT. A stale automatic transition must never silently override an administrative rejection.

### DSP-005 — Administrative review and evidence

An authorized administrator shall be able to examine relevant available participant statements, confirmation timestamps, permitted inquiry history, disputed review content and voluntarily supplied supporting evidence, as applicable to the case type. The administrator may request additional information before deciding.

Access to private inquiries must satisfy INQ-007. Limit access to the case, purpose and authorized information; record attributable audit information. Off-bot communications are not automatically available. A participant's statement, attachment or inquiry history is not automatically proof that the claim is true.

Evidence admissibility, types, sizes, storage, participant visibility, access controls, retention and deletion remain OQ-020, OQ-002 and OQ-031. Do not prescribe file uploads, access to entire conversations or automatic ingestion of external chats before those rules are approved.

### DSP-006 — Rental dispute administrative resolution

An authorized administrator shall be able to confirm the rental or reject its confirmation. Require a decision reason and record the outcome, deciding actor and UTC decision time in an attributable audit record linked to the case and rental confirmation.

Administrative confirmation is a distinct confirmation method; it must not be shown as mutual confirmation or as an independent guarantee of completed rental. Administrative rejection is not automatically a finding of fraud. Preserve the actual participant statements and the decision history; a decision must not silently rewrite a participant's statement.

A request for additional evidence is not a final confirmation or rejection. Whether insufficient evidence leads to a further request, rejection or a separate final outcome, and how that affects eligibility, remain OQ-019. Do not silently choose a default. Rental dispute withdrawal, appeals/reopening and correction of administrative decisions are unresolved under OQ-018. Public review appeals follow DSP-011.

### DSP-007 — Interaction with reviews and ratings

Opening a dispute does not itself grant review eligibility. Administrative resolution concerns the rental claim and is independent of content moderation. An administrative confirmation does not automatically approve the text of a review.

FR-REV owns public presentation and listing rating policy. An already published listing review affected by an open rental-confirmation dispute stays visible with an open-dispute indicator, subject to independent moderation and authorized deletion. Its score is excluded from the listing rating during that rental dispute. A dispute alone must not be used to hide that review or mark its content rejected. Public output must not disclose private dispute evidence or administrative notes.

OQ-021 governs a review awaiting first publication when a dispute opens. OQ-022 governs existing reviews after rejected confirmation or insufficient evidence. After resolution, re-evaluate eligibility according to the approved review rules; do not assume automatic restoration or removal of every disputed review. Ineligible reviews must not contribute to the aggregate. Equal weighting of qualifying listing reviews remains unchanged. Ordinary review disputes follow DSP-012; the rental-dispute indicator and automatic rating exclusion must not be generalized to them or to user reputation ratings.

### DSP-008 — Notification and consistency

FR-NTF governs notification delivery and preferences. Notify the public review author and the affected party about the ordinary review dispute and its resolution, including the outcome of an appeal. Preserve approved rental dispute notification triggers; remaining recipient and content details follow OQ-027. Decision notification fallback follows DSP-014. Do not expose private evidence in notification previews.

Persist valid business transitions and any required outbound intents atomically. Notification failure must not reverse an accepted dispute or decision. Use idempotent command handling and authoritative concurrency control so repeated requests and stale work do not produce duplicate decisions or audit effects.

Coordinate dispute opening, timeout processing and administrative resolution within a consistency boundary that preserves DSP-003–007 and FR-RNT. An automatic transition cannot commit against a state in which an open dispute makes that transition ineligible. Exact ordering of simultaneous valid operations, transaction implementation and conflict responses belong to OQ-018, OQ-033, OQ-036 and OQ-037.

### DSP-009 — Privacy, audit and abuse controls

Enforce least privilege, input validation and rate limits for dispute operations. Do not disclose private evidence, contact details, confirmation references or internal administrative notes to unrelated users. Operational logging shall follow NFR-06 and shall not substitute for the authoritative administrative audit history.

Keep decision reasons attributable and protect them against unauthorized modification or disclosure. Apply retention and deletion/anonymization rules when approved; do not assume evidence or audit records must be retained forever. Exact rate limits, evidence limits and account-removal effects remain OQ-020, OQ-030 and OQ-031. Abuse controls must not silently negate the accepted right of an eligible participant to open a dispute. Apply automatic rate limits and safeguards against repeated knowingly abusive submissions, using the approved FR-ID sanction types and explicitly authorized administrative decisions. Do not impose arbitrary lifetime limits on legitimate disputes about different reviews. Detailed abuse criteria, sanction authority, duration, lifting and appeals remain open; unsuccessful claims or insufficient evidence alone do not establish knowing abuse.

### DSP-010 — Public review dispute eligibility and submission

Allow eligible affected parties to dispute public listing reviews, owner reputation reviews and renter reputation reviews. Private bot feedback is excluded. The dispute must identify the disputed public review, its published content version, the initiating actor and the respondent against whom the dispute is filed. Verify the affected party's relationship to the review or listing; a known identifier alone confers no authority.

Allow an initial dispute within 30 days of first public publication of the review or public publication of materially edited content following renewed approval. Submission for moderation does not start the window. Minor edits do not renew eligibility. A new window applies only to materially changed content, not unchanged allegations against older content. Use authoritative UTC timestamps. The exact materiality criteria for review edits and precise deadline boundary remain to be specified with FR-REV.

Require a dispute reason. Disagreement with a negative rating alone is not sufficient grounds. Enforce one initial dispute and one appeal per review version and prevent duplicate concurrent disputes. Preserve these limits when the review is deleted; exact eligibility and competing-claim handling where multiple affected parties are possible, and review recreation semantics, remain open. Do not reset ordinary dispute or appeal limits through a safety/privacy report.

Coordinate case opening with review edits under REV-005 and preserve the applicable published-version eligibility and limits above. Treatment of an edit already awaiting publication when the case opens remains open under OQ-024 and OQ-043. Whether temporary protective hiding affects filing eligibility or running deadlines remains open under OQ-043 and OQ-046.

### DSP-011 — Public review dispute review and appeal

Only an administrator with the applicable dispute-resolution permission may resolve a public review dispute. Record the decision, reason, actor and UTC time. Target initial administrative review within 72 hours; this is an operational target, not a guaranteed resolution time or automatic closure condition. Evidence requests do not constitute a final decision.

Allow one appeal per review version within 14 days of notification of the administrative decision, based on new evidence or a material error in the decision. Repeated or concurrent submissions must not create additional logical appeals. The appeal must be resolved by an authorized administrator; record its decision and reason. Notify the review author and affected party under DSP-008 and DSP-014.

Apply REV-005 to edit eligibility while an accepted appeal is active and after case closure. The presence of an unused appeal window does not itself keep the case open for that rule.

Marketplace determines appeal eligibility using the notification evidence available under DSP-014 and NTF-010. Decision creation, broker acknowledgement, an unsuccessful attempt and a manual attempt alone do not establish notification. Do not infer a read receipt from external delivery acceptance. Exact notification evidence, the deadline boundary and appeal handling if all authorized channels fail remain open. Appeal reviewer assignment, withdrawal/correction procedures and available resolution outcomes also remain open.

### DSP-012 — Public review dispute effects and separation from moderation

Opening an ordinary public review dispute must not automatically hide the review or exclude its score from the applicable rating aggregate. Rating exclusion requires an authorized administrative decision based on established grounds. Independent moderation, eligibility and authorized deletion rules under FR-MOD and FR-REV still apply. The detailed exclusion grounds, decision effects and rating treatment during temporary protective hiding remain open.

Apply REV-005 to author edits and existing deletion permissions. Opening a dispute does not confer authority to edit or delete another user's review, grant review eligibility or determine rental confirmation. Review deletion does not terminate, suspend or otherwise change the dispute lifecycle. Safety/privacy reports for fraud, threats, privacy violations or potentially illegal content remain available regardless of publication age under FR-MOD; they are not ordinary review appeals and do not renew those limits. Any effect of temporary protective hiding on a public indication of the review or dispute remains open under OQ-043 and OQ-046.

### DSP-013 — Independence from listing and review deletion

Preserve applicable dispute eligibility and existing cases independently of permanent listing deletion. For rental disputes, retain the authoritative confirmation and its recorded owner and renter identities under RNT-010. For review disputes, retain the respondent association and the necessary historical relationship to the disputed review and its content version. Deletion under REV-005 leaves the case lifecycle unchanged. An open case remains open until resolved through the established procedure. Deletion must not invalidate existing dispute rights, reset dispute or appeal limits, or allow the respondent to evade resolution.

Retain only the minimum historical context and evidence necessary to exercise applicable dispute rights and resolve existing cases, subject to the applicable privacy, retention and deletion policies. Do not restore deleted public content, expose it through stale links, or recreate the listing or review solely for case handling. Exact retained fields, evidence requirements, access, retention periods and deletion/anonymization procedures remain open under OQ-020 and OQ-031. No numerical retention schedule is established by this specification.

### DSP-014 — Decision notification fallback

Use Telegram as the primary channel for dispute decision notifications. After a failure that meets the applicable policy, an administrator with explicit permission uses the purpose-limited, audited Marketplace workflow in NTF-010 to revalidate and access a voluntarily provided, communication-authorized email address or phone number. The administrator manually attempts communication and records the outcome and available permitted evidence. If no authorized alternative contact is available, use Telegram exclusively. Preserve unsuccessful and unknown outcomes and keep the decision available for later authorized access. Keep contact details private from other participants.

Notification Service returns relevant Telegram delivery evidence to Marketplace under NTF-003. Marketplace evaluates that evidence and the outcome of any manual fallback under DSP-011. The exact fallback trigger, alternative-channel priority, sufficient evidence of notification and appeal handling when all authorized channels fail remain open under OQ-027–028. Contract details remain under OQ-034–035. Decision delivery and any read-only access for suspended participants remain open under OQ-027 and OQ-045. Fallback applies to dispute decisions only. Phone-based authentication, automated fallback providers and fallback for safety-report decisions remain outside this policy.

## 4. Business workflows

### 4.1. Participant opens a rental dispute

1. Resolve the authoritative rental confirmation and authenticate the participant.
2. Verify participant membership, the approved 90-day deadline policy and permitted dispute lifecycle.
3. Validate the disagreement information under the approved evidence/submission policy.
4. Record the dispute and open-dispute state, with any required outbound intent, in a consistent transaction.
5. Apply the confirmation suspension and public-review effects through the owning feature rules.
6. Return meaningful Russian-language feedback about the recorded dispute. Do not claim it has been resolved or evidence has been verified.

### 4.2. Administrator reviews a rental dispute

1. Verify the administrator's explicit permission and retrieve the relevant case information.
2. Inspect available evidence and participant statements using purpose-limited access.
3. Request additional information if needed; the case remains unresolved.
4. Submit an authorized confirmation or rejection decision with a reason.
5. Persist the decision, audit record, applicable confirmation transition and any required outbound intent consistently.
6. Re-evaluate review eligibility and presentation under FR-REV; deliver relevant notifications according to FR-NTF.

### 4.3. Public review dispute and appeal

1. Authenticate the affected party and resolve the public review and relevant published version.
2. Verify eligibility, publication-based deadline, required reason and the version-specific submission limit.
3. Persist the case and required notification intent consistently; notify the author and affected party without disclosing unrelated private information.
4. An authorized administrator reviews the case, requests further relevant information if necessary and records an attributable decision. The initial review target is 72 hours.
5. Apply only authorized decisions under FR-REV and FR-MOD; do not automatically hide the review or exclude its score merely because the case opened.
6. Notify the parties of the decision, using the fallback policy if necessary. Accept an eligible appeal under DSP-011 and record its authorized outcome.
7. Preserve the case and applicable restrictions if the review or listing is deleted; apply DSP-013.

### 4.4. Lifecycle boundaries

| Business situation | Accepted behavior or decision gate |
|---|---|
| Valid dispute submission | Explicit open-dispute state; no automatic review eligibility. |
| Open or unresolved rental dispute | Automatic confirmation suspended; affected published listing review remains visible subject to independent moderation and authorized deletion, but rating excluded. |
| Open ordinary public review dispute, including an active appeal | Apply REV-005 to edits. No automatic visibility or rating change or rental-confirmation suspension. |
| Eligible public review appeal | One per review version within the notification-based appeal window, based on new evidence or material error. |
| Listing or disputed review deleted | Existing case and applicable rights survive; no public restoration or reset of dispute or appeal limits. |
| Initial review target missed for public review dispute | Case remains open until resolved through the authorized procedure. |
| Administrator requests evidence | Case remains unresolved; request is not a final decision. |
| Administrator confirms rental | Distinct administrative confirmation and audited decision; apply review rules separately. |
| Administrator rejects confirmation | Audited rejection; stale timeout must not override it; review effects subject to OQ-022. |
| Evidence insufficient for a final decision | OQ-019; no default terminal outcome approved. |
| Participant requests rental dispute withdrawal, reopening or another rental dispute | OQ-018; no approved complete transition policy. |

This is a business workflow, not an exhaustive state machine or a prescribed enum. No specific administrator queue, guaranteed resolution SLA, appeal hierarchy or automatic case expiration is assumed. The approved public review initial-review target and appeal limits apply as defined in DSP-011.

## 5. Validation and failure behavior

- Reject unauthorized case access and mutations without exposing unrelated private information.
- Reject invalid submission data according to the approved validation policy, with no partial business effects.
- Reject an administrative decision without its required reason or permission.
- Do not treat failed notification delivery as failed dispute creation or resolution.
- Handle repeated actions without duplicate logical decisions, review effects or outbound intents. Enforce approved review-version limits; distinguish retries from new rental cases according to OQ-018 when resolved.
- Revalidate state for stale administrative actions and scheduled work; do not silently overwrite a conflicting decision.
- Present understandable Russian-language feedback and distinguish an open dispute, a request for evidence, an administrative confirmation and a rejection. Exact interface copy remains subject to interface design.

## 6. Architecture boundary

Marketplace Service owns both dispute types, evidence-access authorization, dispute decisions and authoritative review eligibility. Safety/privacy reporting remains in the moderation context under FR-MOD. Telegram Gateway owns interaction and FSM state, not case decisions. Notification Service owns delivery, retries and deduplication, not dispute eligibility or resolution.

Keep business rules independent of Telegram, HTTP, SQLAlchemy and RabbitMQ. Use the accepted PostgreSQL Transactional Outbox and RabbitMQ architecture for required outbound intents. Use a controllable time input for deadline policies. Define aggregate and transaction boundaries, evidence storage, constraints, integration contracts and scheduling in the relevant architecture documents rather than prescribing ORM models, storage providers or queue topology here.

## 7. Acceptance criteria

These scenarios refine AC-06, AC-07, AC-09 and AC-11. AC-DSP-24 supports AC-12 by verifying safety reporting independently of dispute deadlines. AC-DSP-28 supports AC-13 through approved abuse controls and authorized sanctions. They describe required verification, not executed tests. Cases requiring unresolved decisions are implementation gates rather than permission to invent defaults.

| ID / traceability | Scenario | Expected behavior |
|---|---|---|
| AC-DSP-01 / DSP-001–002 | Recorded owner or renter submits an eligible dispute against a unilateral or timeout-based confirmation. | Record the authorized dispute and explicit open-dispute state. Mutual confirmation is not a prerequisite. |
| AC-DSP-02 / DSP-001,009 | A nonparticipant tries to open or access a dispute using a known rental reference. | Deny; no state change or private data disclosure. |
| AC-DSP-03 / DSP-002 | Submission falls within, exactly at or outside the 90-day window; method changes later. | Apply the approved anchor, boundary and reset policy once OQ-017 is resolved. |
| AC-DSP-04 / DSP-001,008 | Same submission is retried or concurrent requests arrive. | No unintended duplicate logical effects; distinct-case eligibility follows OQ-018. |
| AC-DSP-05 / DSP-003–004 | Automatic confirmation becomes due while a dispute is open. | Do not automatically confirm; retain participant statements. |
| AC-DSP-06 / DSP-004,008 | Timeout and dispute creation execute concurrently, or stale timeout work runs after administrative rejection. | Preserve authoritative ordering and suspension rules; no silent override of rejection. |
| AC-DSP-07 / DSP-005,009 | Explicitly authorized administrator examines relevant case evidence; unauthorized moderator attempts the same access. | Purpose-limited, attributable access for the authorized actor only. |
| AC-DSP-08 / DSP-003,005–006 | Administrator requests additional information. | Case remains unresolved; no affirmative or negative final decision is inferred. |
| AC-DSP-09 / DSP-006 | Authorized administrator confirms the rental with a reason. | Record administrative outcome, actor, reason and time; do not label as mutual. |
| AC-DSP-10 / DSP-006 | Authorized administrator rejects confirmation with a reason. | Record rejection and audit evidence; no automatic fraud finding or timeout override. |
| AC-DSP-11 / DSP-006,008–009 | Unauthorized, reasonless, repeated or conflicting decision command is submitted. | Invalid actions fail without unauthorized changes; retries do not duplicate logical decisions; conflicts follow approved lifecycle policy. |
| AC-DSP-12 / DSP-007 | An already published listing review is affected by an open rental-confirmation dispute. | Review remains visible with the indicator, subject to independent moderation and authorized deletion; its rating is excluded; moderation status is not implicitly rejected. |
| AC-DSP-13 / DSP-007 | Dispute opens for a participant without review eligibility, or administrator confirms a rental whose review is not approved. | No review entitlement from dispute creation alone and no automatic content approval. |
| AC-DSP-14 / DSP-005,007,009 | Public review, notification or log is rendered during a dispute. | No unauthorized evidence or private notes are exposed. |
| AC-DSP-15 / DSP-004,006–007 | Dispute is withdrawn/resolved after timeout, evidence is insufficient, or review awaits publication. | Follow approved OQ-015–019 and OQ-021–022 policies; these dependent cases remain blocked until resolved. |
| AC-DSP-16 / DSP-008 | Process or broker fails after a committed decision with required notification intent. | Decision and audit persist; outbound intent remains recoverable without duplicate internal effects. |
| AC-DSP-17 / DSP-009 | Dispute actions exceed approved abuse limits, or case data reaches its retention boundary. | Apply approved rate-limit and retention policies once OQ-020, OQ-030–031 are resolved. |
| AC-DSP-18 / DSP-010 | Eligible affected party disputes each public review category; another actor or private bot feedback is targeted. | Accept only eligible public review cases; deny unauthorized or out-of-scope submissions. |
| AC-DSP-19 / DSP-010 | Submit within or outside 30 days of public publication; edit materially and obtain renewed approval, or make only a minor edit. | Apply publication-based eligibility only to materially changed content; no renewal for minor edits or moderation submission alone. Verify exact boundaries once approved. |
| AC-DSP-20 / DSP-010–011 | Missing reason, disagreement with a negative rating alone, repeated or concurrent initial disputes and appeals for a review version. | Reject invalid or ineligible claims; enforce one initial dispute and one appeal per version, without duplicate logical effects. |
| AC-DSP-21 / DSP-011 | Appeal based on new evidence or material error within the 14-day notification-based window, or submit an ineligible or late appeal. | Accept only eligible appeals; require new evidence or material error; verify exact boundary and undelivered-notice policy once approved. |
| AC-DSP-22 / DSP-008,011 | Public review dispute is opened, 72-hour review target is missed, and an authorized decision or appeal outcome is later recorded. | Notify the author and affected party; no automatic closure or decision on target expiry; decision is attributable. |
| AC-DSP-23 / DSP-012 | Open an ordinary public review dispute and attempt to edit/delete another user's review or trigger rating exclusion solely from filing. | No automatic hiding, rating exclusion, rental confirmation effect or new edit/delete authority; exclusion requires an authorized decision on established grounds. |
| AC-DSP-24 / DSP-012 | Report fraud, threats, privacy violations or potentially illegal content after an ordinary dispute deadline. | Apply FR-MOD independently of ordinary deadlines; no reset of dispute or appeal limits. |
| AC-DSP-25 / DSP-013 | Owner deletes a listing before an eligible rental dispute is filed or while a dispute is open. | Preserve applicable eligibility, confirmation/participant association and existing case; no restored listing or public access. |
| AC-DSP-26 / DSP-013, REV-005 | An author or administrator with explicit deletion permission deletes a review during an open dispute or active appeal. | Case remains associated with respondent and relevant historical version; no termination, suspension or limit reset solely from deletion. Apply retention and privacy policy once approved. |
| AC-DSP-27 / DSP-011,014 | Telegram decision delivery meets the applicable failure policy. Compare a recipient with an authorized alternative contact and one without. | The authorized administrator performs and records an audited manual attempt when eligible. Otherwise, Telegram remains exclusive. Preserve decision access and distinguish failure, unknown outcomes and manual attempts from evidence sufficient to establish notification. Marketplace does not start appeal timing from a failed attempt alone. |
| AC-DSP-28 / DSP-009 | Repeated knowingly abusive submissions or legitimate disputes concerning different reviews. | Apply approved abuse controls and sanctions within authorization; do not impose an arbitrary lifetime limit on legitimate cases. Detailed thresholds and sanction procedures remain open. |

Use deterministic time in domain/application tests. PostgreSQL integration tests must verify relevant authorization boundaries, concurrent mutation invariants and atomic decision/audit/outbox persistence. Verify public review indicators and aggregate-rating exclusion in integration or end-to-end tests. Verify review-version and appeal limits, deletion independence, notification fallback and separation of dispute effects. Run exact boundary and transition tests when their policies are approved; do not claim verification from this document alone.

## 8. Unresolved decisions and implementation gates

[OPEN_QUESTIONS.md](../OPEN_QUESTIONS.md) is the authoritative register.

- **OQ-017:** exact 90-day window anchor, method-change reset and deadline inclusivity.
- **OQ-018:** rental dispute withdrawal, reopening, repeated/historical cases, lifecycle transitions and concurrency; reason format, correction/appeal behavior and rental-dispute response expectations. Ordinary public review dispute limits and review target are already approved.
- **OQ-019:** insufficient-evidence outcome and consequences for confirmation and review eligibility.
- **OQ-020:** evidence types, sources, sizes, case-specific requirements, access, retained historical context, retention and deletion. Preserve applicable rights and existing cases after deletion; exact retention periods remain open.
- **OQ-015–016:** elapsed timeout and late confirmation after dispute or administrative resolution; owned by FR-RNT.
- **OQ-021–024:** first review publication during a rental dispute, post-resolution review behavior, review recreation and edited-review publication/materiality policy; owned by FR-REV.
- **OQ-002, OQ-027–028, OQ-030–031:** permission scope, notification policy, retry handling, abuse limits and retention.
- **OQ-033–037:** aggregate and transaction boundaries, integration contracts, outbox processing, scheduling and persistence.
- **OQ-043:** unresolved ordinary review dispute eligibility, deadlines, competing claims, lifecycle and appeal administration under DSP-010–013. OQ-024 governs materiality and pending edits.
- **OQ-044:** grounds, scope, duration and reversal of rating exclusion and contribution during protective hiding under FR-REV.
- **OQ-045:** dispute-related sanctions and access to case actions or decisions during suspension under FR-ID. Decision delivery during suspension remains under OQ-027.
- **OQ-046:** effects of temporary protective measures on ordinary dispute filing, deadlines or indicators, in coordination with FR-MOD and OQ-043.

The approved rental dispute 90-day duration, access for either recorded participant, administrative resolution authority, automatic-confirmation suspension, and visible-but-rating-excluded treatment of affected already published listing reviews remain accepted. Open questions block only dependent behavior; they do not authorize new defaults or reopen those decisions.

## 9. Out of scope and related documents

Out of scope: payment refunds, escrow, legal arbitration, automatic fraud judgments, independent verification of a physical rental, unrestricted external chat ingestion, and automated final case decisions. No implementation, database schema or runtime verification is asserted.

- [Main Technical Specification](../REQUIREMENTS.md) — FR-DSP, FR-RNT, FR-REV, AC-06, AC-07, AC-09, AC-11, AC-12, AC-13.
- [Glossary](../GLOSSARY.md), [Open Questions](../OPEN_QUESTIONS.md).
- [Identity and Access](identity-and-access.md), [Inquiries](inquiries.md), [Rental Confirmation](rental-confirmation.md), [Moderation](moderation.md).
- [Listings](listings.md), [Reviews](reviews.md), [Notifications](notifications.md).

Apply relevant approved architecture and engineering standards. Detailed persistence, evidence storage and integration contracts belong to their architecture documents when established.

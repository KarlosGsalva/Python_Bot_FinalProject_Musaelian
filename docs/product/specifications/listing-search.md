# Feature Specification — Listing Search

**Project:** `Python_Bot_FinalProject_Musaelian`\
**Parent requirement:** FR-SRC\
**Related requirements:** FR-ID, FR-LST, FR-MOD, FR-GEO, FR-SAV, FR-INQ, FR-PUB; NFR-01, NFR-03–06, NFR-08; AC-03, AC-12\
**Version:** 0.2\
**Date:** 2026-12-07\
**Status:** Requirements baseline reflecting owner-approved decisions; unresolved policies remain explicitly open.

## 1. Purpose and scope

Allow registered users to discover eligible rental listings through the Russian-language Telegram interface using combined keyword, location, geographic radius and rental-price filters. Users shall be able to navigate paginated results, inspect current listing details and receive an explicit no-results response.

This specification owns the behavior of interactive listing search and the shared matching semantics used by saved searches. It does not own listing eligibility, geographic data representation, monetary policy, contact disclosure, alert delivery or the physical search implementation. Use the domain terminology in [GLOSSARY.md](../GLOSSARY.md).

## 2. Actors and permissions

- **Registered user:** may execute searches and inspect eligible public listing details with applicable terms and privacy acceptance and current authorization under FR-ID.
- **Listing owner:** may use discovery as a registered user; ownership does not grant a bypass of public search eligibility. Owner-only listing management belongs to FR-LST.
- **System worker:** may evaluate matching criteria for an authorized saved-search workflow under FR-SAV; it cannot bypass listing eligibility or subscription policy.

Apply the common authorization rules in [identity-and-access.md](identity-and-access.md). Moderation and administrative views of non-public content are separate use cases, not privileged variants of public search.

## 3. Detailed requirements and invariants

### SRC-001 — Public listing eligibility

Every public search result and public listing detail shall satisfy the canonical LST-005 rule in [listings.md](listings.md): the listing exists, is active, has valid approval of its current public content and is not subject to an administrative restriction preventing public access or new inquiries. All conditions must hold. Drafts, pending or rejected content, inactive listings, listings with invalidated approval and listings subject to such a restriction shall not appear in public discovery.

Material edits, unpublishing, republication, applicable administrative restrictions and permanent deletion affect eligibility according to FR-LST and FR-MOD. Authorized temporary protective measures that restrict public access must be reflected in current eligibility; submitting a report alone does not impose a restriction. The effects of account-level sanctions on existing listings remain open under FR-ID; do not infer automatic unpublishing from account suspension. A deleted listing cannot appear in results or through historical links. Public search shall not serve an older approved content version as a fallback after an edit requiring renewed moderation. Revalidate public eligibility when handling a detail request or a stale Telegram entry point. FR-INQ owns authorization of new inquiries.

### SRC-002 — Combined search criteria

Support the following filter categories, subject to their owning validation policies:

| Criterion | Meaning and authority |
|---|---|
| Keyword | Match listing title or description under SRC-003. |
| City or location | Match validated geographic data under FR-GEO. |
| Geographic radius | Match listings with usable coordinates within the specified radius under FR-GEO. |
| Minimum price per rental-period unit | Optional lower price bound under SRC-005 and LST-003. |
| Maximum price per rental-period unit | Optional upper price bound under SRC-005 and LST-003. |

A listing shall satisfy all applicable criteria in the requested combination as well as SRC-001. For example, supplying a keyword, city and price range shall not return a listing that matches only the keyword and city. Alternative matching within a single filter (such as multiple keyword tokens) is governed by that filter's approved semantics.

Omitted criteria shall not silently acquire unapproved defaults. Whether a request with no filters is supported, and how simultaneous city and radius criteria are interpreted, remain subject to OQ-009 and OQ-007. Do not silently discard a requested filter to broaden results.

### SRC-003 — Keyword matching

Support keyword matching against listing titles and descriptions. A match may originate in either field according to the approved keyword policy. Do not require the same keyword to occur in both fields.

Exact matching, substring matching, full-text semantics, tokenization, multiple-word AND/OR behavior, case and accent handling, language-specific normalization, relevance scoring and keyword length limits remain unresolved under OQ-009. Do not infer these rules from the chosen database or search library. Apply the same approved matching policy to interactive search and saved-search matching.

### SRC-004 — City and radius filtering

Use the curated city catalog and validated geographic data described by FR-GEO. City-only discovery shall remain possible for listings lacking usable coordinates. A radius query shall require a valid center and shall not match listings lacking suitable coordinates.

Do not silently substitute approximate city coordinates for a listing's missing coordinates unless such representation has been explicitly approved by FR-GEO. Do not silently fall back from a requested radius filter to city-only search. Geographic coverage, coordinate semantics, radius bounds, defaults, permitted increments and exact distance-boundary behavior remain open under OQ-006–008.

The precise private location shall not be exposed to search users. A public result may include only geographic information permitted by FR-GEO; whether and at what precision a computed distance may be shown requires approval of the location disclosure policy.

### SRC-005 — Price filtering

Interpret each price bound as an amount per one rental-period unit in the applicable currency under LST-003. Support a lower bound alone, an upper bound alone and both bounds together. Validate supplied bounds as finite, non-negative exact decimal amounts; reject negative or non-finite values and a range in which the minimum exceeds the maximum. Zero is a valid explicit bound, not an omitted value.

Apply the approved monetary policy in LST-003: free rentals have a price of zero and no business-defined maximum listing price is imposed. Include free listings when they satisfy the requested criteria and LST-005; do not exclude them because the price is zero. A user-selected maximum price filter is not a business-defined maximum listing price. Use Decimal in application code and NUMERIC in PostgreSQL for exact monetary representation. Technical representation limits, supported currencies and rental-period units, precision, rounding, exact boundary comparisons, and mixed-currency or mixed-period filtering, presentation and ordering remain open under OQ-004. Do not compare prices in incompatible currencies or rental-period units directly, including zero prices. Do not automatically convert currencies or rental-period units or compare rental totals.

Missing price bounds are not equivalent to zero. Invalid or incompatible criteria shall not be silently coerced, ignored or replaced with another range.

### SRC-006 — Shared matching semantics

Interactive discovery and saved-search matching shall use the same approved criterion validation, normalization, listing eligibility and match rules. Given the same criteria and the same authoritative listing state, the underlying match decision shall be consistent in both workflows.

Matching is distinct from result ordering, pagination, alert opt-in, deduplication and notification delivery. A match alone does not authorize a saved-search notification. Refer to FR-SAV for when alerts may be generated and FR-NTF for delivery behavior.

### SRC-007 — Results and public details

Before permitting in-bot search, pagination or a public listing detail read, establish trusted Telegram identity and enforce completed application registration, applicable terms acceptance and privacy notice acknowledgment, and current authorization under ID-001, ID-002, ID-004 and ID-006.

Return only eligible matching listings. Results shall provide enough permitted public information to identify the offer and open its current public details. Apply the contact-disclosure rules of FR-INQ and the location-disclosure rules of FR-GEO. Do not expose moderation notes, private owner data, private coordinates or internal security identifiers as public content.

The exact result presentation and supported ordering choices remain open under OQ-009 and, for mixed monetary units, OQ-004. The public details operation shall verify current eligibility independently of any earlier search response.

### SRC-008 — Ordering and pagination

Support paginated navigation through matching results. Under an unchanged data set, navigation shall use a deterministic ordering and a stable tie-breaker so eligible results are not unintentionally repeated or omitted across pages. Ordering shall not change which listings satisfy the matching policy.

Default ordering, permitted sorting options, relevance behavior, page size, pagination strategy, query/result limits and consistency expectations when listings change during navigation remain open under OQ-009. No snapshot consistency or cursor-based implementation is approved merely by this requirement. Regardless of pagination strategy, each new public read must enforce SRC-001.

### SRC-009 — Empty results and failures

A successful search with no eligible matches shall display an explicit no-results response in Russian. It shall not present listings that fail LST-005 or any selected criterion as replacements for the empty result.

Invalid criteria, authorization failures and temporary infrastructure failures shall be distinguishable from a successful empty result. Provide meaningful, sanitized user-facing feedback and allow correction or retry where appropriate. Do not disclose internal exceptions or return stale ineligible results as a fallback. Exact interface strings and interaction controls are not prescribed here.

## 4. Main workflows

### 4.1. Execute a combined search

1. Establish trusted user identity and verify completed registration, applicable acceptance and current permissions under FR-ID.
2. Collect the requested criteria and validate them against the approved search, money and geographic policies.
3. If validation fails, return a meaningful validation response without silently dropping criteria.
4. Evaluate the combined criteria and authoritative public listing eligibility.
5. Apply the approved ordering and pagination policy.
6. Return permitted result information or an explicit no-results response.
7. When the user selects a listing, revalidate its current eligibility under LST-005 and applicable authorization before returning details.

### 4.2. Navigate search results

1. Associate the navigation request with the applicable search criteria and ordering context.
2. Validate navigation inputs and reject invalid or unauthorized navigation requests.
3. Obtain the requested page under the approved pagination policy and current eligibility rules.
4. Return permitted results and navigation information, or an appropriate empty or invalid-navigation response as defined by the approved policy.

The representation and lifetime of navigation state, handling of changed criteria, and exact end-of-results behavior remain under OQ-009 and the future interaction design. Telegram FSM state is not the authority for listing visibility.

### 4.3. Reuse criteria in a saved search

FR-SAV owns creation, modification and alert subscription of a saved search. Reuse the same supported criteria and matching policy defined here; do not introduce an independent search language for notification matching. A saved search is not a persisted copy of previously returned listings.

## 5. Validation, consistency and security

- Validate criterion types, text lengths, geographic references, monetary bounds and pagination inputs before applying the approved policies. Enforce limits at the authoritative application boundary, not only in Telegram UI handlers.
- Treat search text and navigation values as untrusted input. Persistence adapters must use parameterized queries or equivalent safe binding; never interpolate user input into executable query expressions.
- Apply public eligibility and matching to a consistent authoritative read. A listing may change after a response has been produced; an already delivered Telegram message is not proof of continued eligibility. Revalidate later detail and inquiry operations rather than promising immutable search results.
- Enforce approved rate limits and resource bounds. Exact thresholds and rate-limit backend failure behavior remain open under OQ-030.
- Minimize public response data and sanitize operational logs. Do not log precise private coordinates, private contact data or other sensitive search payloads. Retention of search-related data remains subject to OQ-031.
- Keep interactive search read-only with respect to marketplace business records. Explicit saved-search creation and inquiries are separate authorized operations; search execution shall not itself create a subscription or contact the owner.

## 6. Architecture boundary

The accepted target places Discovery inside Marketplace Service, with PostgreSQL/PostGIS for persistence and spatial querying. The Telegram Gateway owns interaction state and delegates authoritative search to Marketplace; Notification Service does not own listing matching or public visibility.

Keep search rules and application orchestration independent of aiogram, HTTP, SQLAlchemy and PostGIS where practical. The database adapter must implement the same approved matching semantics verified by core tests. Spatial query design, text-search mechanisms, indexes, query plans, data models and API contracts belong to architecture and integration documents, not this product specification.

No particular full-text search configuration, index type, page-token format or performance target is approved by this document. OQ-032, OQ-034 and OQ-037 govern the applicable design and verification gaps.

## 7. Acceptance criteria

These scenarios refine AC-03 and support AC-12 through enforcement of authorized protective visibility restrictions under AC-SRC-17. Policy-dependent cases require the relevant open decision to be approved before their expected values are finalized. They are acceptance requirements, not executed test results.

| ID / traceability | Scenario | Expected behavior |
|---|---|---|
| AC-SRC-01 / SRC-001 | Search encounters approved active, inactive, draft, rejected, pending, administratively restricted and permanently deleted listings with otherwise matching historical or current data | Only existing listings satisfying every LST-005 condition are returned. |
| AC-SRC-02 / SRC-002–005 | Combined keyword, city, radius and price criteria are supplied | Only listings satisfying every applicable criterion and public eligibility are returned. |
| AC-SRC-03 / SRC-003 | A qualifying keyword occurs in a title or description | Match under the same approved keyword policy; verify nonmatches and multiple-token cases against OQ-009 decisions. |
| AC-SRC-04 / SRC-004 | City-only query finds a matching listing without usable coordinates | Listing may match if it satisfies the approved city criteria and other filters. |
| AC-SRC-05 / SRC-004 | Radius query encounters a listing without usable coordinates or outside the permitted distance | Listing does not match; verify exact boundary behavior after OQ-008 is resolved. |
| AC-SRC-06 / SRC-004 | Radius query has no valid center | Invalid criteria are reported; no implicit city-only fallback occurs. |
| AC-SRC-07 / SRC-005 | Minimum-only, maximum-only and two-bound price criteria are supplied | Apply the approved exact decimal money policy and boundary rules. Do not compare incompatible currencies or rental-period units directly. |
| AC-SRC-08 / SRC-005, SRC-009 | Minimum exceeds maximum or another criterion is invalid | Return meaningful validation feedback; do not silently broaden the query. |
| AC-SRC-09 / SRC-006 | Interactive and saved-search matching evaluate the same criteria and listing state | Match decisions agree; notification eligibility remains governed separately by FR-SAV. |
| AC-SRC-10 / SRC-008 | User navigates multiple pages in an unchanged data set | Ordering is deterministic; results are not unintentionally repeated or omitted across pages. |
| AC-SRC-11 / SRC-001, SRC-007 | A listing is materially edited, unpublished, subject to an applicable administrative restriction or permanently deleted after a result was displayed | Subsequent public search and detail requests enforce current eligibility; stale links cannot bypass it. |
| AC-SRC-12 / SRC-009 | Valid search has no matches, or search infrastructure fails | Empty results and execution failures receive distinct meaningful responses. |
| AC-SRC-13 / SRC-004, SRC-007 | Results contain listings with private location and restricted contact information | Only permitted public fields are returned; sensitive values are not exposed. |
| AC-SRC-14 / SRC-002, SRC-008–009 | Malformed navigation or malicious search text is supplied | Safely validate or interpret input under approved policy; no unauthorized data disclosure or query manipulation occurs. |
| AC-SRC-15 / SRC-005, SRC-006 | Eligible free and positive-price listings are evaluated against compatible criteria that match their prices | Free listings participate normally in interactive and saved-search matching; no business-defined maximum listing price is applied. Missing bounds remain distinct from explicit zero bounds. Exact boundary cases follow OQ-004. |
| AC-SRC-16 / SRC-005, SRC-009 | A supplied price bound is zero, negative, non-finite, or the minimum exceeds the maximum | Zero is accepted as a supplied bound under the applicable currency and period policy; reject negative or non-finite bounds and reversed ranges without silently dropping criteria. |
| AC-SRC-17 / SRC-001, SRC-006, SRC-007 | An authorized protective restriction blocks public access to an otherwise eligible matching listing; compare with report submission alone | Restricted listing is excluded from discovery, public details and saved-search matching. A report alone does not change eligibility. Independent account-level sanctions follow FR-ID. |
| AC-SRC-18 / SRC-007, ID-002, ID-004, ID-006 | A Telegram user requests search results, a subsequent page or eligible listing details before completing registration or required acceptance. Repeat after completion. | Return results or details only after registration and required acceptance are complete and current authorization permits access. An otherwise eligible user can use these operations without optional contact details or direct-contact disclosure consent. |

Use core/domain and application tests for matching and orchestration, and real PostgreSQL/PostGIS integration tests for production query semantics, public eligibility and pagination. Verify relevant access and Telegram navigation contracts when those adapters exist. The engineering testing strategy owns test levels, coverage and execution requirements.

## 8. Open decisions and implementation gates

Consult [OPEN_QUESTIONS.md](../OPEN_QUESTIONS.md) before implementing policy-dependent behavior:

- **OQ-004:** supported currencies and rental-period units, numeric precision, rounding, technical representation limits, comparability, mixed-unit presentation/ordering and exact price-boundary semantics; coordinate with LST-003. Free rentals and the absence of a business-defined maximum listing price are approved and must not be reopened.
- **OQ-006–008:** geographic coverage, location representation, combined city/radius semantics, permissible distance disclosure, and radius bounds and boundaries; FR-GEO owns the geographic policy.
- **OQ-009:** keyword semantics, unfiltered searches, default and optional ordering, deterministic tie-breaking, pagination limits and navigation behavior under concurrent changes. Also clarify whether public search should exclude a user's own listings by default; no such exclusion has been approved.
- **OQ-010–011:** saved-search alerts, repeat matching, subscription rules and queued alerts; FR-SAV owns these policies.
- **OQ-002, OQ-012, OQ-030–031:** administrative permission scope, contact disclosure, abuse controls and retention/privacy rules.
- **OQ-045:** unresolved effects of account-level sanctions on existing listings under FR-ID and FR-LST. Search applies current LST-005 eligibility.
- **OQ-032, OQ-034, OQ-037:** measurable targets, integration contracts, persistence design and indexes.

The detailed examples of policies requiring clarification above refine the existing questions; they are not newly approved requirements. Do not hard-code defaults or treat a library's default behavior as a business decision. Independent implementation may proceed when its approved scope does not rely on an unresolved answer.

## 9. Out of scope

Recommendation engines, personalized ranking, external geocoding, independent public web search, exchange-rate conversion and a separate search microservice are not included in this MVP specification. No search engine or additional infrastructure dependency is introduced by this document.

## 10. Related documents

Existing references: [REQUIREMENTS.md](../REQUIREMENTS.md) — AC-03 (primary) and AC-12 (supporting); [GLOSSARY.md](../GLOSSARY.md), [OPEN_QUESTIONS.md](../OPEN_QUESTIONS.md), [identity-and-access.md](identity-and-access.md), [listings.md](listings.md), and [moderation.md](moderation.md).

Related features: [Geolocation](geolocation.md), [Saved searches](saved-searches.md), [Inquiries](inquiries.md), [Notifications](notifications.md), [Telegram publications](telegram-publications.md). Applicable architecture and engineering documents govern implementation design and verification; this specification does not assert implemented or tested functionality.

# Feature Specification — Geolocation

**Project:** `Python_Bot_FinalProject_Musaelian`\
**Parent requirement:** FR-GEO\
**Related requirements:** FR-ID, FR-LST, FR-MOD, FR-SRC, FR-SAV, FR-PUB; NFR-01, NFR-03–05, NFR-08; AC-03, AC-04, AC-08, AC-12\
**Version:** 0.2\
**Date:** 2026-12-07\
**Status:** Requirements baseline reflecting owner-approved decisions; unresolved policies remain explicitly open.

## 1. Purpose and scope

Support location-based discovery of rental listings using a curated city catalog and geographic coordinates voluntarily shared through Telegram. Users shall be able to search by city without supplying coordinates and perform radius searches when a valid geographic center is available.

This specification owns geographic representation, validation, matching and disclosure policies. Listing ownership and lifecycle belong to FR-LST; combined search, ordering and pagination belong to FR-SRC; subscriptions and alerts belong to FR-SAV. The physical persistence model and spatial query implementation belong to architecture documentation. Use the terms defined in [GLOSSARY.md](../GLOSSARY.md).

The MVP does not rely on an external geocoding provider. It must not be presented as a navigation, routing, address-verification or live-tracking system.

## 2. Actors and permissions

- **Listing owner:** may provide and update the location of their own listing, subject to FR-ID and FR-LST. Ownership does not authorize editing another user's location.
- **Registered user:** may select supported geographic criteria for interactive search and saved searches, and voluntarily supply a search center.
- **System worker:** may evaluate the geographic portion of an authorized saved-search workflow, without bypassing public eligibility or consent rules.
- **Catalog maintainer:** an authorized maintenance responsibility, not an automatically granted user role. The identity of the maintainer and catalog update mechanism remain open under OQ-006 and OQ-002.

Apply [identity-and-access.md](identity-and-access.md) for trusted actor identity and permissions. A Telegram location payload does not establish listing ownership or the truth of an asserted item location.

## 3. Detailed requirements and invariants

### GEO-001 — Curated city catalog

Provide a curated catalog of supported city/location records for selection in listing management and geographic search. Validate selected catalog references against the supported catalog; do not treat arbitrary city text as a verified catalog entry.

A catalog record must be distinguishable from other records, including cities with identical display names. The supported countries and cities, authoritative source, identifiers, naming/localization, disambiguation fields, maintenance process and catalog versioning remain unresolved under OQ-006.

Do not assume that every city has a usable center coordinate or that a city center accurately represents the location of an item within that city. The representation of city centers is subject to OQ-007.

### GEO-002 — Listing location

Associate a listing with its validated city and, when voluntarily supplied and applicable, geographic coordinates, in accordance with LST-002 and FR-LST. A city-only listing is a supported location representation; absence of coordinates must not automatically make that listing ineligible for city-based discovery.

Distinguish a city reference, a supplied geographic position and an approximate public location. Do not convert a missing position into a fabricated point or treat a catalog center as an actual item position. Whether an explicitly identified approximation may be used for matching requires approval under OQ-007.

The policy for coordinates without a selected city, city/coordinate disagreement, coordinate precision, and how a city-only location is represented remains open. Draft completeness and required fields at submission belong to OQ-003 and FR-LST.

### GEO-003 — Voluntary Telegram coordinates and search centers

Allow users to voluntarily share geographic coordinates through the Telegram interface for the relevant listing or search workflow. Do not require location sharing for city-only search or infer consent to publish a position from the act of sharing it.

A radius query requires a valid search center. A search center is a distinct concept from the location of a listing. Do not silently use a previous user's location, an unrelated listing position, a device location or a city center in place of the requested center.

The supported sources of search centers beyond user-supplied coordinates, city-center selection behavior, retention of search centers, and exact consent/purpose requirements remain subject to OQ-007, OQ-001 and OQ-031. No continuous tracking or external address lookup is required by this specification.

### GEO-004 — Geographic input validation

Validate location references and coordinate inputs at the authoritative application boundary before storing or applying them. UI-side checks alone are insufficient.

For geographic latitude and longitude, reject missing components of a supplied pair, nonnumeric or nonfinite values and values outside the geographic latitude range [-90, 90] or longitude range [-180, 180]. Keep latitude and longitude unambiguous at adapter boundaries; zero is a valid coordinate value, not a missing-value marker.

These are geographic validity constraints, not decisions about storage precision, normalization, supported territory or the spatial schema. Exact accepted numeric formats, precision, rounding and consistency with a selected city must be defined under OQ-007. Do not silently clamp invalid positions to a valid range or substitute a different point.

Validate radius input using GEO-006. Return meaningful Russian-language validation feedback without exposing internal exceptions or other users' geographic data. A rejected change shall not alter the existing valid location.

### GEO-005 — City-based matching

Match city criteria using the approved city catalog and location semantics. A listing without usable coordinates may match a city-only query if its city satisfies the requested criterion and it meets all other applicable search requirements.

Do not use a radius around the city center as a silent substitute for city membership. The exact interpretation of city boundaries, catalog aliases, related localities and simultaneous city/radius criteria remains open under OQ-006–007.

Geographic matching does not override LST-005 or SRC-001. Public discovery requires that the listing exists, is active, has valid approval of its current public content and is not subject to an administrative restriction preventing public access or new inquiries. These conditions apply to city-only and radius-based discovery alike. An owner's management view is a separate use case.

Authorized protective visibility restrictions under MOD-013 shall take effect in authoritative eligibility immediately, independently of Telegram synchronization. Submitting a safety or privacy report alone does not impose a restriction. The effects of account-level sanctions on existing listings remain open under FR-ID.

### GEO-006 — Radius-based matching

Support matching listings by geographic distance from a valid search center. The radius defines the maximum geographic distance according to the approved distance-boundary policy; road distance, travel time and route calculation are outside this scope.

- A requested radius filter shall require a valid center and a valid radius.
- Listings lacking suitable coordinates shall not match a radius query.
- Listings clearly outside the requested radius shall not match; listings clearly inside may match if all other criteria and eligibility conditions hold.
- Invalid center or radius input shall not silently become city-only or unfiltered search.
- No omitted radius shall acquire an unapproved default.

The default radius, minimum, maximum, permitted increments, accepted input units and exact behavior at the distance boundary require approval under OQ-008. Do not hard-code example values such as 10 km or 1–100 km as requirements.

The exact meaning of a combined city/radius query must be resolved under OQ-007. Once resolved, apply every requested criterion under SRC-002 rather than dropping a filter to broaden the result.

### GEO-007 — Location privacy and public disclosure

Protect precise private coordinates and private home addresses. Public listing details, search results, Telegram publications, saved-search alerts and other public representations shall expose only approved location information. A publicly displayed approximate location must not be described as the actual precise position.

Public output shall not leak precise private coordinates through payload fields, links, maps, error messages or derived values. Whether a computed distance, rounded position or approximate locality may be exposed, and at which precision, remains open under OQ-007. Evaluate repeated queries and distance-based inference when defining the disclosure policy.

Voluntary collection of a coordinate for one purpose does not by itself authorize using it for a different purpose. Enforce applicable consent, purpose restrictions and authorization in the application layer. Do not log precise private coordinates or sensitive location payloads.

Unauthorized disclosure of personal location data may be reported under the safety and privacy reporting policy in FR-MOD. Access to relevant private geographic evidence for such a case requires explicit authorization, purpose limitation and attributable audit information under MOD-014. Do not expose reporter identity, private evidence or restricted location information in public status messages. Retention, deletion and access rules remain subject to OQ-001, OQ-002, OQ-020, OQ-031 and the applicable security standards.

### GEO-008 — Location changes and dependent workflows

Only an authorized owner may update their listing location. Validate the replacement data before persisting it and apply FR-LST and FR-MOD to material changes to owner-controlled public location content. A successful material edit invalidates the applicable approval and removes public eligibility atomically at commit under LST-006, including public details and new inquiries. Renewed approval alone is insufficient to restore eligibility: all LST-005 conditions must hold. Do not expose an older approved location or listing revision as a public fallback.

Whether a change solely to a private coordinate used in public matching requires renewed moderation, and how normalized or equivalent locations are recognized, must be clarified under OQ-005 and OQ-007. Do not infer that a field is non-material solely because the exact coordinate is not public.

Search, publication and saved-search alert links shall revalidate authoritative listing eligibility and applicable disclosure permissions when used. Saved-search matching shall use the same approved geographic policy as interactive discovery under SRC-006. Before delivery of a queued matching alert, revalidate eligibility under SAV-008 and NTF-002, including current subscription, consent and LST-005. Do not send alerts known to be ineligible or expose restricted geographic information. Repeat-alert eligibility and detailed handling of changed criteria remain owned by FR-SAV and FR-NTF, not by geographic matching.

### GEO-009 — Consistency and failure behavior

Handle invalid geographic criteria distinctly from a successful search that has no eligible matches. A catalog or spatial-query failure must not silently remove a requested location criterion or expose unfiltered, stale or ineligible results. Return sanitized failure feedback and allow retry where appropriate.

Catalog updates must not silently reinterpret existing listing or saved-search location references as a different city. Policies for renamed, merged, retired or unsupported catalog entries and existing references require approval under OQ-006. Persist authoritative location changes and applicable outbound event intent consistently with NFR-01 and NFR-02; delivery failure shall not undo a committed business change.

## 4. Main workflows

### 4.1. Provide a listing location

1. Establish the authenticated owner and authorize the listing operation under FR-ID and FR-LST.
2. Select a supported city and optionally provide coordinates under the approved geographic policy.
3. Validate the selected location, supplied coordinate pair and applicable consent.
4. On validation failure, allow correction without replacing existing valid data.
5. Persist the valid location through the listing use case and apply its draft, submission or moderation rules.
6. Expose only the approved public representation once the listing is eligible.

### 4.2. Search by city

1. Select a supported city and any other search filters.
2. Validate criteria according to FR-SRC and GEO-001–005.
3. Evaluate city matching, including city-only listings, together with the other requested criteria and public eligibility.
4. Return permitted results or an explicit no-results response.

### 4.3. Search by radius

1. Obtain a valid search center through an approved input mechanism.
2. Obtain and validate the requested radius and any additional filters.
3. Exclude listings without suitable coordinates and evaluate distance matching using the approved geographic policy.
4. Apply the other requested criteria and authoritative listing eligibility.
5. Return permitted results or an explicit no-results response without exposing private coordinates.

### 4.4. Reuse geographic criteria in a saved search

Persist and reuse validated geographic criteria only under FR-SAV and the applicable retention and consent policy. An equivalent interactive search and saved-search match shall produce the same geographic match decision for the same listing state. Notification subscription, deduplication and delivery remain independent of the geographic predicate.

## 5. Geographic matching decision examples

The examples below describe geographic matching only; every public result must also satisfy all other requested criteria and all LST-005 conditions. They do not establish unapproved distance limits or exact boundary behavior.

| Listing location | Requested geographic criterion | Geographic outcome |
|---|---|---|
| Matching catalog city, no usable coordinates | City only | May match. |
| Nonmatching catalog city | City only | Does not match under the approved city policy. |
| No usable coordinates | Valid radius query | Does not match. |
| Suitable coordinates clearly inside the radius | Valid radius query | May match. |
| Suitable coordinates clearly outside the radius | Valid radius query | Does not match. |
| Suitable coordinates exactly on the boundary | Valid radius query | OQ-008; boundary policy not yet approved. |
| Any location | Radius without valid center | Invalid request, not a successful empty search. |
| Any location | Simultaneous city and radius criteria | Apply the approved combined semantics; OQ-007. |

## 6. Architectural boundary

The accepted target architecture assigns discovery and listing location to Marketplace Service, with PostgreSQL/PostGIS for spatial search. Telegram Gateway collects and translates inputs; it does not own authoritative listing coordinates. Notification Service consumes the information necessary for permitted delivery, not the Marketplace spatial database.

The pure Python domain/application core shall be testable without PostgreSQL, PostGIS, Telegram or a geocoding provider. Geographic policy and persistence/query implementation must remain separated. The eventual DAL design shall satisfy the approved distance and privacy semantics.

Physical spatial types, coordinate storage conventions, distance functions, indexes, migrations and query-plan verification belong to data architecture under OQ-037.

## 7. Acceptance criteria

These scenarios refine AC-03 and support AC-04, AC-08 and AC-12 through geographic matching-alert eligibility, publication and stale-link disclosure rules, and authorized protective visibility restrictions. Cases dependent on unresolved questions must be completed once the relevant decision is approved; do not report them as passed before implementation and verification.

| ID / requirement | Scenario | Expected outcome |
|---|---|---|
| AC-GEO-01 / GEO-001 | Select a supported city from the approved catalog. | Valid city reference is accepted; unknown references are rejected. |
| AC-GEO-02 / GEO-002, GEO-005 | Search by city for an eligible listing without coordinates. | Listing can match the city and other criteria. |
| AC-GEO-03 / GEO-003 | User declines Telegram coordinate sharing. | City-only search remains available. |
| AC-GEO-04 / GEO-004 | Submit a partial, nonfinite or out-of-range coordinate pair. | Validation fails; prior valid data remains unchanged. |
| AC-GEO-05 / GEO-004 | Submit valid coordinates containing a zero component in a supported context. | Zero is not treated as missing; other approved constraints still apply. |
| AC-GEO-06 / GEO-006 | Request radius search without a valid center. | Validation error; no implicit fallback. |
| AC-GEO-07 / GEO-006 | Radius search includes listings without suitable coordinates. | Such listings do not match. |
| AC-GEO-08 / GEO-006 | Eligible listings are clearly inside and outside the valid radius. | Inside candidates may match; outside candidates do not. |
| AC-GEO-09 / GEO-006 | Radius is at an approved limit or distance lies exactly on the boundary. | Behavior follows OQ-008 decisions; test both sides of the boundary. |
| AC-GEO-10 / GEO-005–006 | Inactive, rejected, pending, approval-invalidated, permanently deleted or administratively restricted listing otherwise matches city or radius criteria. | No public result or eligible matching alert; geographic matching cannot override LST-005. |
| AC-GEO-11 / GEO-007 | Public details, search, publication or alert contain location information. | Precise private coordinates and private addresses are not disclosed. |
| AC-GEO-12 / GEO-008 | Non-owner attempts to change a listing location. | Authorization rejects the change without mutation. |
| AC-GEO-13 / GEO-008 | Owner makes a valid material edit to public listing location. | Renewed moderation is required; public eligibility is lost at commit. No old-version fallback; restoration requires all LST-005 conditions. |
| AC-GEO-14 / GEO-008 | Interactive and saved search evaluate identical geographic criteria and listing state. | Geographic match decisions agree. |
| AC-GEO-15 / GEO-009 | Geographic catalog or spatial query fails. | Failure is distinguished from no results; requested filters are not silently dropped. |
| AC-GEO-16 / GEO-002, GEO-006 | Listing lacks coordinates but its city has a center. | No implicit substitution of the center for the listing position. |
| AC-GEO-17 / GEO-005, GEO-007 | A report concerning disclosure of private location data is submitted for an otherwise eligible listing; an authorized moderator later applies a protective visibility restriction. | Report submission alone does not change eligibility. The authorized restriction immediately blocks public discovery; case information remains confidential. |
| AC-GEO-18 / GEO-007–008 | A geographic matching alert is queued and the listing becomes ineligible, the subscription is disabled or applicable consent no longer permits delivery. | Do not initiate delivery of known-ineligible work; historical links revalidate current authorization and eligibility. No precise private location is disclosed. |

Use focused domain/application tests and, when the spatial DAL is implemented, integration tests against actual PostgreSQL/PostGIS to verify approved distance, coordinate and privacy semantics. Include boundary cases, combined filters, authorization and failure handling. The testing strategy owns test-level requirements and coverage evidence.

## 8. Open decisions

Consult [OPEN_QUESTIONS.md](../OPEN_QUESTIONS.md); this section identifies dependencies rather than duplicating the register as an independent decision source.

- **OQ-006:** supported countries/cities, catalog source, maintenance, disambiguation and handling existing references when catalog records change.
- **OQ-007:** retained and exposed coordinate precision, city-only representation, city-center approximations, search-center sources, city/coordinate consistency, combined city/radius semantics and distance disclosure. Clarify treatment of edits to private matching coordinates in coordination with OQ-005.
- **OQ-008:** radius defaults, bounds, increments, input units and exact distance-boundary semantics.
- **OQ-001–003, OQ-005:** consent, permissions, required listing fields and applicable moderation transitions.
- **OQ-009–011:** search limits and saved-search behavior, including repeat alerts and subscription policy.
- **OQ-020, OQ-030–031:** geographic evidence access and retention, abuse controls, geographic inference risks, and deletion/anonymization rules.
- **OQ-045:** account-level sanction effects on existing listings under FR-ID and FR-LST, including geographic discovery.
- **OQ-046:** report handling under MOD-011–014 for unauthorized disclosure of private geographic information. Geographic evidence access remains governed by GEO-007 and MOD-014.
- **OQ-037:** spatial persistence, constraints, indexes and migrations; technical architecture owns these decisions.

The open questions above do not establish implementation defaults or reopen approved geographic policies. Independent implementation work may proceed where it does not depend on unresolved policy.

## 9. Out of scope

External geocoding and reverse-geocoding providers, street-address lookup, road routing, travel-time search, continuous location tracking, public disclosure of precise private locations and a separate geolocation microservice are not part of the initial approved approach. Do not add a location provider or external data dependency without a separately reviewed decision.

## 10. Related documents

- [Main Technical Specification](../REQUIREMENTS.md) — FR-GEO, FR-SRC, NFR-03–04; AC-03 (primary), AC-04, AC-08 and AC-12 (supporting).
- [Domain Glossary](../GLOSSARY.md) — geographic terms.
- [Open Questions Register](../OPEN_QUESTIONS.md) — authoritative decision status.
- [Identity and Access](identity-and-access.md) — authorization and consent.
- [Listing Management](listings.md) — listing location and material edits.
- [Moderation](moderation.md) — approval lifecycle.
- [Listing Search](listing-search.md) — combined search and matching behavior.

Related features: [Saved searches](saved-searches.md), [Notifications](notifications.md), [Telegram publications](telegram-publications.md). Spatial persistence and query design belong to the applicable architecture and engineering documents.

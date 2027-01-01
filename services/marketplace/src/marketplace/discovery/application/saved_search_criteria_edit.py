"""Pure validation of non-coordinate saved-search criteria replacements."""

from asyncio import CancelledError
from dataclasses import replace
from datetime import datetime
from typing import NoReturn

from marketplace.discovery.application.catalog import CityCatalogPort
from marketplace.discovery.application.saved_search_boundary_checks import (
    validate_active_cities,
    validate_city_disambiguation,
    validate_city_lookup_response,
)
from marketplace.discovery.application.saved_search_ports import (
    SavedSearchNotFoundError,
    raise_sanitized,
)
from marketplace.discovery.application.saved_search_validation import (
    validate_owner_records,
    validate_saved_search_id,
    validate_search_criteria_input,
    validate_user_id,
    validate_utc_timestamp,
)
from marketplace.discovery.domain.criteria import SearchCriteria
from marketplace.discovery.domain.location import (
    CityCatalogEntry,
    CityId,
    CityStatus,
    InactiveCityError,
    UnknownCityError,
)
from marketplace.discovery.domain.saved_search import (
    DuplicateSavedSearchError,
    SavedSearch,
    SavedSearchCriteria,
    SavedSearchId,
    SavedSearchValidationError,
    canonical_criteria_key,
)
from marketplace.identity.domain.values import UserId


def validate_criteria_replacement(
    *,
    owner_user_id: UserId,
    saved_search_id: SavedSearchId,
    existing_non_removed: tuple[SavedSearch, ...],
    criteria: SearchCriteria,
) -> SavedSearchCriteria:
    """Validate a replacement against a complete, current owner collection."""
    owner = validate_user_id(owner_user_id)
    target = validate_saved_search_id(saved_search_id)
    records = validate_owner_records(owner, existing_non_removed)
    if not any(record.saved_search_id == target for record in records):
        raise_sanitized(SavedSearchNotFoundError("Saved search not found"))
    candidate = validate_search_criteria_input(criteria)
    key = canonical_criteria_key(candidate)
    if any(
        record.saved_search_id != target and record.canonical_key == key
        for record in records
    ):
        raise_sanitized(
            DuplicateSavedSearchError("An equivalent saved search already exists")
        )
    return candidate


async def prepare_criteria_replacement(
    *,
    owner_user_id: UserId,
    saved_search_id: SavedSearchId,
    existing_non_removed: tuple[SavedSearch, ...],
    criteria: SearchCriteria,
    updated_at: datetime,
    city_catalog: CityCatalogPort,
) -> SavedSearch:
    """Prepare an immutable criteria edit of the validated target."""
    candidate = validate_criteria_replacement(
        owner_user_id=owner_user_id,
        saved_search_id=saved_search_id,
        existing_non_removed=existing_non_removed,
        criteria=criteria,
    )
    target = next(
        record
        for record in existing_non_removed
        if record.saved_search_id == saved_search_id
    )
    normalized_time = validate_utc_timestamp(updated_at, "Edit timestamp")
    if normalized_time < target.updated_at:
        raise SavedSearchValidationError(
            "Edit timestamp cannot precede updated timestamp"
        )
    recovered = False
    if target.criteria.city_id is not None or candidate.city_id is not None:
        recovered = await _validate_city_places(
            city_catalog, target.criteria.city_id, candidate.city_id
        )
    return replace(
        target,
        criteria=candidate,
        updated_at=normalized_time,
        alerts_enabled=target.alerts_enabled and not recovered,
    )


def _require_distinct_places(entries: tuple[CityCatalogEntry, ...]) -> None:
    places: dict[tuple[str, str, str], CityId] = {}
    for entry in entries:
        place = (entry.country_code, entry.region_name, entry.name_ru)
        if places.setdefault(place, entry.city_id) != entry.city_id:
            raise_sanitized()


async def _validate_city_places(
    catalog: CityCatalogPort, old_id: CityId | None, proposed_id: CityId | None
) -> bool:
    try:
        active = validate_active_cities(await catalog.list_active())
        historical = (
            validate_city_lookup_response(old_id, await catalog.get_by_id(old_id))
            if old_id is not None
            else None
        )
        if proposed_id == old_id:
            proposed = historical
        elif proposed_id is not None:
            proposed = validate_city_lookup_response(
                proposed_id, await catalog.get_by_id(proposed_id)
            )
        else:
            proposed = None
    except CancelledError as error:
        _raise_clean_cancellation(error)
    except Exception:
        raise_sanitized()
    resolved = tuple(entry for entry in (historical, proposed) if entry is not None)
    _require_distinct_places(active + resolved)
    for reference, entry in ((old_id, historical), (proposed_id, proposed)):
        _validate_active_membership(active, reference, entry)
    if old_id is not None and historical is None:
        raise_sanitized()
    if proposed_id is not None:
        if proposed is None:
            raise_sanitized(UnknownCityError("City is missing from the catalog"))
        if proposed.status is not CityStatus.ACTIVE:
            raise_sanitized(InactiveCityError("City is unavailable for selection"))
    return historical is not None and historical.status is not CityStatus.ACTIVE


def _validate_active_membership(
    active: tuple[CityCatalogEntry, ...],
    reference: CityId | None,
    entry: CityCatalogEntry | None,
) -> None:
    if entry is None:
        if any(city.city_id == reference for city in active):
            raise_sanitized()
        return
    try:
        validate_city_disambiguation(entry, active)
    except SavedSearchValidationError:
        raise_sanitized()


def _raise_clean_cancellation(error: CancelledError) -> NoReturn:
    # Preserve the original cancellation without inspecting its diagnostics.
    error.args = ()
    error.__dict__.pop("__notes__", None)
    try:
        raise error from None
    except CancelledError as caught:
        caught.__context__ = None
        raise

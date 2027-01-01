"""Pure validation of non-coordinate saved-search criteria replacements."""

from marketplace.discovery.application.saved_search_ports import (
    SavedSearchNotFoundError,
    raise_sanitized,
)
from marketplace.discovery.application.saved_search_validation import (
    validate_owner_records,
    validate_saved_search_id,
    validate_search_criteria_input,
    validate_user_id,
)
from marketplace.discovery.domain.criteria import SearchCriteria
from marketplace.discovery.domain.saved_search import (
    DuplicateSavedSearchError,
    SavedSearch,
    SavedSearchCriteria,
    SavedSearchId,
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

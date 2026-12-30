"""Pure structural validators for non-coordinate saved searches."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from enum import Enum
from typing import cast
from unicodedata import category, combining
from uuid import UUID

from marketplace.discovery.domain.criteria import (
    KeywordFilter,
    PriceFilter,
    SearchCriteria,
    SearchCriteriaValidationError,
    normalize_keyword_text,
)
from marketplace.discovery.domain.location import CityId
from marketplace.discovery.domain.saved_search import (
    MAX_ACTIVE_SAVED_SEARCHES_PER_OWNER,
    CanonicalSearchCriteriaKey,
    SavedSearch,
    SavedSearchCriteria,
    SavedSearchId,
    SavedSearchRadiusNotAuthorizedError,
    SavedSearchValidationError,
    normalize_saved_search_name,
)
from marketplace.identity.domain.permissions import is_resource_owner
from marketplace.identity.domain.values import UserId
from marketplace.listings.domain.money import Currency, RentalPeriodUnit

_FORBIDDEN_TEXT_CATEGORIES = frozenset({"Cc", "Zl", "Zp", "Cs"})
_UUID_INT_UPPER_BOUND = 1 << 128


def require_declared_enum[E: Enum](value: object, enum_cls: type[E], message: str) -> E:
    """Require an exact declared member of enum_cls verified by identity."""
    if type(value) is enum_cls:
        for member in enum_cls:
            if value is member:
                return member
    raise SavedSearchValidationError(message)


def read_slot(obj: object, attr: str, message: str) -> object:
    """Read a required slot from a validated exact-type object."""
    try:
        return getattr(obj, attr)
    except AttributeError:
        raise SavedSearchValidationError(message) from None


def _validate_uuid_wrapper[T](value: object, expected_type: type[T], label: str) -> T:
    if type(value) is not expected_type:
        raise SavedSearchValidationError(f"Exact {label} type is required")
    raw = read_slot(value, "value", f"{label} is missing its UUID")
    if type(raw) is not UUID:
        raise SavedSearchValidationError(f"{label} must contain an exact UUID")
    raw_int = read_slot(raw, "int", f"{label} UUID is uninitialized")
    if type(raw_int) is not int or not 0 <= raw_int < _UUID_INT_UPPER_BOUND:
        raise SavedSearchValidationError(f"{label} must contain a valid 128-bit UUID")
    return cast(T, value)


def validate_saved_search_id(value: object) -> SavedSearchId:
    """Require an exact SavedSearchId holding an exact UUID."""
    return _validate_uuid_wrapper(value, SavedSearchId, "SavedSearchId")


def validate_user_id(value: object) -> UserId:
    """Require an exact UserId holding an exact UUID."""
    return _validate_uuid_wrapper(value, UserId, "UserId")


def validate_city_id(value: object) -> CityId:
    """Require an exact CityId holding an exact UUID."""
    return _validate_uuid_wrapper(value, CityId, "CityId")


def validate_utc_timestamp(value: object, name: str) -> datetime:
    """Require an exact UTC-aware datetime and verify zero-offset wall time."""
    if type(value) is not datetime:
        raise SavedSearchValidationError(f"{name} must be an exact UTC datetime")
    expected_utc = datetime(
        value.year,
        value.month,
        value.day,
        value.hour,
        value.minute,
        value.second,
        value.microsecond,
        tzinfo=UTC,
    )
    try:
        offset = value.utcoffset()
    except Exception:
        raise SavedSearchValidationError(
            f"{name} has an invalid UTC timezone"
        ) from None
    if type(offset) is not timedelta or offset != timedelta(0):
        raise SavedSearchValidationError(f"{name} must be an exact UTC datetime")
    try:
        converted = value.astimezone(UTC)
    except Exception:
        raise SavedSearchValidationError(
            f"{name} has an invalid UTC timezone"
        ) from None
    if (
        type(converted) is not datetime
        or converted.tzinfo is not UTC
        or converted != expected_utc
    ):
        raise SavedSearchValidationError(f"{name} has an inconsistent UTC timezone")
    return expected_utc


def validate_trimmed_single_line(value: object, name: str) -> str:
    """Require already-trimmed, non-empty, single-line exact str text."""
    if type(value) is not str:
        raise SavedSearchValidationError(f"{name} must be a string")
    if not value or value != value.strip():
        raise SavedSearchValidationError(f"{name} must be trimmed non-empty text")
    if any(category(ch) in _FORBIDDEN_TEXT_CATEGORIES for ch in value):
        raise SavedSearchValidationError(f"{name} contains a forbidden character")
    return value


def _check_normalized_amount(raw: object, expected: Decimal | None) -> None:
    if raw is None and expected is None:
        return
    if type(raw) is not Decimal or expected is None:
        raise SavedSearchValidationError("Price bound must be an exact Decimal")
    if raw.as_tuple() != expected.as_tuple():
        raise SavedSearchValidationError("Price bound is not canonically normalized")


def validate_price_filter(value: object) -> PriceFilter:
    """Revalidate exact PriceFilter and normalized Decimal bounds."""
    if type(value) is not PriceFilter:
        raise SavedSearchValidationError("Exact PriceFilter type is required")
    currency = require_declared_enum(
        read_slot(value, "currency", "Price filter is missing currency"),
        Currency,
        "Valid currency is required",
    )
    unit = require_declared_enum(
        read_slot(value, "period_unit", "Price filter is missing period unit"),
        RentalPeriodUnit,
        "Valid period unit is required",
    )
    min_raw = read_slot(value, "min_amount", "Price filter is missing min_amount")
    max_raw = read_slot(value, "max_amount", "Price filter is missing max_amount")
    if (min_raw is not None and type(min_raw) is not Decimal) or (
        max_raw is not None and type(max_raw) is not Decimal
    ):
        raise SavedSearchValidationError("Price bounds must be exact Decimals")
    try:
        rebuilt = PriceFilter(
            currency=currency,
            period_unit=unit,
            min_amount=min_raw,
            max_amount=max_raw,
        )
    except SearchCriteriaValidationError:
        raise SavedSearchValidationError(
            "Price filter violates monetary rules"
        ) from None
    _check_normalized_amount(min_raw, rebuilt.min_amount)
    _check_normalized_amount(max_raw, rebuilt.max_amount)
    if rebuilt != value:
        raise SavedSearchValidationError("Price filter does not match normalized form")
    return value


def _restore_combining_io_preimage(token: str) -> str:
    chars = list(token)
    last = len(chars) - 1
    for index, char in enumerate(chars):
        if char == "е" and index < last and combining(chars[index + 1]) != 0:
            chars[index] = "ё"
    return "".join(chars)


def _is_valid_normalized_token(token: str) -> bool:
    if normalize_keyword_text(token) == token:
        return True
    if "ё" in token:
        return False
    candidate = _restore_combining_io_preimage(token)
    return candidate != token and normalize_keyword_text(candidate) == token


def _validate_keyword_token(token: object) -> str:
    if type(token) is not str or not token:
        raise SavedSearchValidationError("Keyword token must be a non-empty string")
    if any(ch.isspace() or category(ch) in _FORBIDDEN_TEXT_CATEGORIES for ch in token):
        raise SavedSearchValidationError("Keyword token contains forbidden characters")
    if not _is_valid_normalized_token(token):
        raise SavedSearchValidationError("Keyword token is not canonically normalized")
    return token


def validate_keyword_filter(value: object) -> KeywordFilter:
    """Revalidate KeywordFilter tokens while preserving single-char deduplication."""
    if type(value) is not KeywordFilter:
        raise SavedSearchValidationError("Exact KeywordFilter type is required")
    tokens = read_slot(value, "tokens", "Keyword filter is missing tokens")
    if type(tokens) is not tuple or not 1 <= len(tokens) <= 8:
        raise SavedSearchValidationError("Keyword tokens must be a tuple of 1 to 8")
    checked = tuple(_validate_keyword_token(token) for token in tokens)
    if len(set(checked)) != len(checked) or len(" ".join(checked)) > 100:
        raise SavedSearchValidationError("Keyword tokens violate uniqueness or length")
    return value


def _validate_criteria_components(
    price: object, keyword: object, city_id: object
) -> None:
    if price is not None:
        validate_price_filter(price)
    if keyword is not None:
        validate_keyword_filter(keyword)
    if city_id is not None:
        validate_city_id(city_id)


def _reject_if_radius(value: object) -> None:
    try:
        radius = getattr(value, "radius", None)
    except Exception:
        raise SavedSearchValidationError(
            "Criteria radius attribute could not be inspected"
        ) from None
    if radius is not None:
        raise SavedSearchRadiusNotAuthorizedError(
            "Saving radius search coordinates is not authorized"
        )


def validate_saved_criteria(value: object) -> SavedSearchCriteria:
    """Require exact SavedSearchCriteria with fully validated non-coordinate fields."""
    if type(value) is not SavedSearchCriteria:
        _reject_if_radius(value)
        raise SavedSearchValidationError(
            "Exact non-coordinate saved search criteria are required"
        )
    price = read_slot(value, "price", "Saved criteria is missing price")
    keyword = read_slot(value, "keyword", "Saved criteria is missing keyword")
    city_id = read_slot(value, "city_id", "Saved criteria is missing city_id")
    _validate_criteria_components(price, keyword, city_id)
    return value


def validate_search_criteria_input(value: object) -> SavedSearchCriteria:
    """Validate caller SearchCriteria input and convert to SavedSearchCriteria."""
    if type(value) is SearchCriteria:
        radius = read_slot(value, "radius", "Search criteria is missing radius")
        if radius is not None:
            raise SavedSearchRadiusNotAuthorizedError(
                "Saving radius search coordinates is not authorized"
            )
        price = read_slot(value, "price", "Search criteria is missing price")
        keyword = read_slot(value, "keyword", "Search criteria is missing keyword")
        city_id = read_slot(value, "city_id", "Search criteria is missing city_id")
        _validate_criteria_components(price, keyword, city_id)
        return SavedSearchCriteria.from_search_criteria(value)
    if issubclass(type(value), SearchCriteria):
        _reject_if_radius(value)
    raise SavedSearchValidationError("Exact validated search criteria are required")


def _validate_record_identity(
    record: object,
) -> tuple[SavedSearch, SavedSearchId, UserId]:
    if type(record) is not SavedSearch:
        raise SavedSearchValidationError("Exact SavedSearch record is required")
    rec_id = validate_saved_search_id(
        read_slot(record, "saved_search_id", "Record is missing saved_search_id")
    )
    rec_owner = validate_user_id(
        read_slot(record, "owner_user_id", "Record is missing owner_user_id")
    )
    return record, rec_id, rec_owner


def validate_record_identity_and_owner(
    record: object, expected_id: SavedSearchId
) -> UserId:
    """Validate only SavedSearch identity and owner before inspecting content."""
    expected = validate_saved_search_id(expected_id)
    _, rec_id, rec_owner = _validate_record_identity(record)
    if rec_id != expected:
        raise SavedSearchValidationError("Saved search ID does not match request")
    return rec_owner


def _validate_stored_name(name: object) -> str | None:
    if name is None:
        return None
    if type(name) is not str or normalize_saved_search_name(name) != name:
        raise SavedSearchValidationError("Stored saved search name is invalid")
    return name


def _validate_stored_utc(value: object, name: str) -> datetime:
    normalized = validate_utc_timestamp(value, name)
    if type(value) is not datetime or value.tzinfo is not UTC:
        raise SavedSearchValidationError(f"{name} must use canonical UTC tzinfo")
    return normalized


def _verify_canonical_restoration(
    *,
    sid: SavedSearchId,
    owner: UserId,
    criteria: SavedSearchCriteria,
    name: str | None,
    alerts: bool,
    created: datetime,
    updated: datetime,
    removed: datetime | None,
) -> None:
    restored = SavedSearch.restore(
        saved_search_id=sid,
        owner_user_id=owner,
        criteria=criteria,
        name=name,
        alerts_enabled=alerts,
        created_at=created,
        updated_at=updated,
        removed_at=removed,
    )
    expected_fields = (sid, owner, criteria, name, alerts, created, updated, removed)
    restored_fields = (
        restored.saved_search_id,
        restored.owner_user_id,
        restored.criteria,
        restored.name,
        restored.alerts_enabled,
        restored.created_at,
        restored.updated_at,
        restored.removed_at,
    )
    if restored_fields != expected_fields or restored.alerts_enabled is not alerts:
        raise SavedSearchValidationError("Stored record failed canonical restoration")


def validate_stored_record(record: object) -> SavedSearch:
    """Revalidate all fields and invariants of a persisted SavedSearch record."""
    valid_record, sid, owner = _validate_record_identity(record)
    criteria = validate_saved_criteria(
        read_slot(valid_record, "criteria", "Record is missing criteria")
    )
    name = _validate_stored_name(
        read_slot(valid_record, "name", "Record is missing name")
    )
    alerts = read_slot(
        valid_record, "alerts_enabled", "Record is missing alerts_enabled"
    )
    if type(alerts) is not bool:
        raise SavedSearchValidationError("Stored alerts_enabled must be a bool")
    created = _validate_stored_utc(
        read_slot(valid_record, "created_at", "Record is missing created_at"),
        "Created timestamp",
    )
    updated = _validate_stored_utc(
        read_slot(valid_record, "updated_at", "Record is missing updated_at"),
        "Updated timestamp",
    )
    raw_removed = read_slot(valid_record, "removed_at", "Record is missing removed_at")
    removed = (
        None
        if raw_removed is None
        else _validate_stored_utc(raw_removed, "Removed timestamp")
    )
    _verify_canonical_restoration(
        sid=sid,
        owner=owner,
        criteria=criteria,
        name=name,
        alerts=alerts,
        created=created,
        updated=updated,
        removed=removed,
    )
    return valid_record


def validate_owner_records(
    owner_user_id: UserId, records: object
) -> tuple[SavedSearch, ...]:
    """Validate an owner's active saved-search tuple within quota and uniqueness."""
    owner = validate_user_id(owner_user_id)
    if type(records) is not tuple:
        raise SavedSearchValidationError("Owner saved searches must be an exact tuple")
    if len(records) > MAX_ACTIVE_SAVED_SEARCHES_PER_OWNER:
        raise SavedSearchValidationError("Owner saved search collection exceeds quota")
    seen_ids: set[SavedSearchId] = set()
    seen_keys: set[CanonicalSearchCriteriaKey] = set()
    validated: list[SavedSearch] = []
    for item in records:
        _, rec_id, rec_owner = _validate_record_identity(item)
        if not is_resource_owner(owner, rec_owner):
            raise SavedSearchValidationError("Record is not active for this owner")
        if rec_id in seen_ids:
            raise SavedSearchValidationError("Duplicate ID or canonical key in store")
        rec = validate_stored_record(item)
        if rec.is_removed:
            raise SavedSearchValidationError("Record is not active for this owner")
        key = rec.canonical_key
        if key in seen_keys:
            raise SavedSearchValidationError("Duplicate ID or canonical key in store")
        seen_ids.add(rec_id)
        seen_keys.add(key)
        validated.append(rec)
    return tuple(validated)

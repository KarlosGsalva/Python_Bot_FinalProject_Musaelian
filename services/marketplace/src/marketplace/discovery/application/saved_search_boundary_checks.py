"""Pure boundary validators for saved-search identity, legal, access, and cities."""

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from functools import wraps
from typing import cast
from uuid import UUID

from marketplace.discovery.application.saved_search_validation import (
    read_slot,
    require_declared_enum,
    validate_city_id,
    validate_trimmed_single_line,
    validate_user_id,
    validate_utc_timestamp,
)
from marketplace.discovery.domain.location import (
    CityCatalogEntry,
    CityId,
    CityStatus,
    GeoPoint,
    LocationValidationError,
)
from marketplace.discovery.domain.saved_search import SavedSearchValidationError
from marketplace.identity.domain.legal import (
    PrivacyNoticeAcknowledgment,
    RequiredLegalVersions,
    TermsOfServiceAcceptance,
)
from marketplace.identity.domain.user import RegisteredUser, RegistrationState
from marketplace.identity.domain.values import (
    TelegramUserId,
    TrustedTelegramIdentity,
    UserId,
)

_USERNAME_RE = re.compile(r"[A-Za-z0-9_]+")
_COUNTRY_CODE_RE = re.compile(r"[A-Z]{2}")
_MAX_CITY_NAME_LEN = 100
_MAX_REGION_NAME_LEN = 120
_MAX_CITY_RADIUS_KM = 500


def _suppress_error_chain[**P, R](fn: Callable[P, R]) -> Callable[P, R]:
    @wraps(fn)
    def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
        try:
            return fn(*args, **kwargs)
        except SavedSearchValidationError as exc:
            raise exc from None

    return wrapper


@_suppress_error_chain
def validate_telegram_user_id(value: object) -> TelegramUserId:
    """Require an exact TelegramUserId holding a positive exact int."""
    if type(value) is not TelegramUserId:
        raise SavedSearchValidationError("Exact TelegramUserId type is required")
    raw = read_slot(value, "value", "Telegram user ID is missing its value")
    if type(raw) is not int or raw <= 0:
        raise SavedSearchValidationError("Telegram user ID must be a positive int")
    return value


@_suppress_error_chain
def validate_trusted_actor(actor: object) -> TrustedTelegramIdentity:
    """Require an exact TrustedTelegramIdentity with normalized username."""
    if type(actor) is not TrustedTelegramIdentity:
        raise SavedSearchValidationError(
            "Exact TrustedTelegramIdentity type is required"
        )
    validate_telegram_user_id(
        read_slot(actor, "telegram_user_id", "Actor is missing telegram_user_id")
    )
    username = read_slot(
        actor, "telegram_username", "Actor is missing telegram_username"
    )
    if username is not None and (
        type(username) is not str or _USERNAME_RE.fullmatch(username) is None
    ):
        raise SavedSearchValidationError("Actor Telegram username is invalid")
    return actor


def _validate_policy_version(value: object, message: str) -> str:
    if type(value) is not str or not value or value != value.strip():
        raise SavedSearchValidationError(message)
    return value


def _validate_legal_utc(value: object, name: str) -> datetime:
    if type(value) is not datetime or value.tzinfo is not UTC:
        raise SavedSearchValidationError(f"{name} must use canonical UTC tzinfo")
    return validate_utc_timestamp(value, name)


@_suppress_error_chain
def validate_terms_acceptance(value: object) -> TermsOfServiceAcceptance:
    """Require an exact TermsOfServiceAcceptance with canonical UTC timestamp."""
    if type(value) is not TermsOfServiceAcceptance:
        raise SavedSearchValidationError(
            "Exact TermsOfServiceAcceptance type is required"
        )
    _validate_policy_version(
        read_slot(value, "version", "Terms acceptance is missing version"),
        "Terms acceptance version is invalid",
    )
    _validate_legal_utc(
        read_slot(value, "accepted_at", "Terms acceptance is missing accepted_at"),
        "Terms acceptance timestamp",
    )
    return value


@_suppress_error_chain
def validate_privacy_acknowledgment(value: object) -> PrivacyNoticeAcknowledgment:
    """Require an exact PrivacyNoticeAcknowledgment with canonical UTC timestamp."""
    if type(value) is not PrivacyNoticeAcknowledgment:
        raise SavedSearchValidationError(
            "Exact PrivacyNoticeAcknowledgment type is required"
        )
    _validate_policy_version(
        read_slot(value, "version", "Privacy acknowledgment is missing version"),
        "Privacy acknowledgment version is invalid",
    )
    _validate_legal_utc(
        read_slot(
            value,
            "acknowledged_at",
            "Privacy acknowledgment is missing acknowledged_at",
        ),
        "Privacy acknowledgment timestamp",
    )
    return value


@_suppress_error_chain
def validate_required_legal_versions(value: object) -> RequiredLegalVersions:
    """Require an exact RequiredLegalVersions with normalized policy versions."""
    if type(value) is not RequiredLegalVersions:
        raise SavedSearchValidationError("Exact RequiredLegalVersions type is required")
    _validate_policy_version(
        read_slot(
            value, "terms_version", "Required legal versions missing terms_version"
        ),
        "Required terms version is invalid",
    )
    _validate_policy_version(
        read_slot(
            value,
            "privacy_notice_version",
            "Required legal versions missing privacy_notice_version",
        ),
        "Required privacy notice version is invalid",
    )
    return value


@dataclass(frozen=True, slots=True, repr=False)
class ActorRegistrationOutcome:
    """Validated actor registration state and internal user ID only."""

    state: RegistrationState
    user_id: UserId | None

    def __post_init__(self) -> None:
        try:
            if type(self) is not ActorRegistrationOutcome:
                raise SavedSearchValidationError(
                    "Exact ActorRegistrationOutcome type is required"
                )
            state = require_declared_enum(
                self.state,
                RegistrationState,
                "Exact RegistrationState is required",
            )
            if state is RegistrationState.UNREGISTERED:
                if self.user_id is not None:
                    raise SavedSearchValidationError(
                        "Unregistered actor cannot carry a user ID"
                    )
                return
            validate_user_id(self.user_id)
        except SavedSearchValidationError as exc:
            raise exc from None


@_suppress_error_chain
def validate_identity_lookup_response(
    actor: object,
    user: object,
    required_versions: object,
) -> ActorRegistrationOutcome:
    """Validate an identity lookup response against actor and legal versions."""
    valid_actor = validate_trusted_actor(actor)
    valid_versions = validate_required_legal_versions(required_versions)
    if user is None:
        return ActorRegistrationOutcome(
            state=RegistrationState.UNREGISTERED,
            user_id=None,
        )
    if type(user) is not RegisteredUser:
        raise SavedSearchValidationError("Exact RegisteredUser type is required")
    user_id = validate_user_id(
        read_slot(user, "user_id", "Registered user is missing user_id")
    )
    user_identity = validate_trusted_actor(
        read_slot(
            user, "telegram_identity", "Registered user is missing telegram_identity"
        )
    )
    if user_identity.telegram_user_id.value != valid_actor.telegram_user_id.value:
        raise SavedSearchValidationError("Registered user does not match trusted actor")
    terms_raw = read_slot(
        user, "terms_acceptance", "Registered user is missing terms_acceptance"
    )
    privacy_raw = read_slot(
        user,
        "privacy_notice_acknowledgment",
        "Registered user is missing privacy_notice_acknowledgment",
    )
    terms = None if terms_raw is None else validate_terms_acceptance(terms_raw)
    privacy = (
        None if privacy_raw is None else validate_privacy_acknowledgment(privacy_raw)
    )
    is_current = (
        terms is not None
        and terms.version == valid_versions.terms_version
        and privacy is not None
        and privacy.version == valid_versions.privacy_notice_version
    )
    state = (
        RegistrationState.REGISTERED_CURRENT
        if is_current
        else RegistrationState.REGISTERED_REQUIRES_LEGAL_RECORDS
    )
    return ActorRegistrationOutcome(state=state, user_id=user_id)


@_suppress_error_chain
def validate_access_decision(decision: object) -> bool:
    """Require an exact boolean feature-access decision."""
    if type(decision) is not bool:
        raise SavedSearchValidationError("Access decision must be an exact bool")
    return decision


def _validate_geo_point(value: object) -> GeoPoint:
    if type(value) is not GeoPoint:
        raise SavedSearchValidationError("Exact GeoPoint type is required")
    lat = read_slot(value, "latitude", "City center is missing latitude")
    lon = read_slot(value, "longitude", "City center is missing longitude")
    if type(lat) is not Decimal or type(lon) is not Decimal:
        raise SavedSearchValidationError("City center coordinates must be Decimals")
    try:
        rebuilt = GeoPoint(lat, lon)
    except LocationValidationError:
        raise SavedSearchValidationError(
            "City center coordinates are invalid"
        ) from None
    if (
        lat.as_tuple() != rebuilt.latitude.as_tuple()
        or lon.as_tuple() != rebuilt.longitude.as_tuple()
    ):
        raise SavedSearchValidationError("City center coordinates are not canonical")
    return value


def _validate_city_text(value: object, limit: int, name: str) -> str:
    text = validate_trimmed_single_line(value, name)
    if len(text) > limit:
        raise SavedSearchValidationError(f"{name} exceeds maximum length")
    return text


def _validate_merge_target(city_id: CityId, status: CityStatus, target: object) -> None:
    if status is CityStatus.MERGED:
        if target is None:
            raise SavedSearchValidationError("Merged city requires a target city ID")
        valid_target = validate_city_id(target)
        if valid_target.value == city_id.value:
            raise SavedSearchValidationError("Merged city cannot target itself")
        return
    if target is not None:
        raise SavedSearchValidationError("Only a merged city may have a merge target")


def _validate_reference_area(center: object, radius: object) -> None:
    if center is not None:
        _validate_geo_point(center)
    if radius is None:
        return
    if type(radius) is not int or not 1 <= radius <= _MAX_CITY_RADIUS_KM:
        raise SavedSearchValidationError("City radius must be an int from 1 to 500")
    if center is None:
        raise SavedSearchValidationError("City radius requires a reference center")


@_suppress_error_chain
def validate_city_catalog_entry(entry: object) -> CityCatalogEntry:
    """Require an exact CityCatalogEntry with valid status and reference area."""
    if type(entry) is not CityCatalogEntry:
        raise SavedSearchValidationError("Exact CityCatalogEntry type is required")
    city_id = validate_city_id(
        read_slot(entry, "city_id", "City catalog entry is missing city_id")
    )
    country_code = read_slot(
        entry, "country_code", "City catalog entry is missing country_code"
    )
    if (
        type(country_code) is not str
        or _COUNTRY_CODE_RE.fullmatch(country_code) is None
    ):
        raise SavedSearchValidationError("City country code is invalid")
    _validate_city_text(
        read_slot(entry, "name_ru", "City catalog entry is missing name_ru"),
        _MAX_CITY_NAME_LEN,
        "City name",
    )
    _validate_city_text(
        read_slot(entry, "region_name", "City catalog entry is missing region_name"),
        _MAX_REGION_NAME_LEN,
        "Region name",
    )
    status = require_declared_enum(
        read_slot(entry, "status", "City catalog entry is missing status"),
        CityStatus,
        "Exact CityStatus is required",
    )
    merge_target = read_slot(
        entry,
        "merged_into_city_id",
        "City catalog entry is missing merged_into_city_id",
    )
    _validate_merge_target(city_id, status, merge_target)
    center = read_slot(entry, "center", "City catalog entry is missing center")
    radius = read_slot(
        entry, "max_radius_km", "City catalog entry is missing max_radius_km"
    )
    _validate_reference_area(center, radius)
    return entry


@_suppress_error_chain
def validate_city_lookup_response(
    expected_city_id: object, entry: object
) -> CityCatalogEntry | None:
    """Validate a city lookup-by-ID response without redirecting inactive cities."""
    expected = validate_city_id(expected_city_id)
    if entry is None:
        return None
    valid_entry = validate_city_catalog_entry(entry)
    if valid_entry.city_id.value != expected.value:
        raise SavedSearchValidationError(
            "City catalog entry does not match requested city"
        )
    return valid_entry


@_suppress_error_chain
def validate_active_cities(entries: object) -> tuple[CityCatalogEntry, ...]:
    """Require an exact tuple of unique ACTIVE CityCatalogEntry instances."""
    if type(entries) is not tuple:
        raise SavedSearchValidationError("Active cities must be an exact tuple")
    seen_ids: set[UUID] = set()
    for item in entries:
        valid = validate_city_catalog_entry(item)
        if valid.status is not CityStatus.ACTIVE:
            raise SavedSearchValidationError(
                "Active city collection cannot contain inactive entries"
            )
        raw_id = valid.city_id.value
        if raw_id in seen_ids:
            raise SavedSearchValidationError(
                "Active city collection contains duplicate city IDs"
            )
        seen_ids.add(raw_id)
    return cast(tuple[CityCatalogEntry, ...], entries)


def _geo_points_match(left: GeoPoint | None, right: GeoPoint | None) -> bool:
    if left is None or right is None:
        return left is right
    return (
        left.latitude.as_tuple() == right.latitude.as_tuple()
        and left.longitude.as_tuple() == right.longitude.as_tuple()
    )


def _entries_match(left: CityCatalogEntry, right: CityCatalogEntry) -> bool:
    return (
        left.city_id.value == right.city_id.value
        and left.country_code == right.country_code
        and left.name_ru == right.name_ru
        and left.region_name == right.region_name
        and left.status is right.status
        and _geo_points_match(left.center, right.center)
        and left.max_radius_km == right.max_radius_km
    )


def _find_by_city_id(
    active: tuple[CityCatalogEntry, ...], city_id: CityId
) -> CityCatalogEntry | None:
    for item in active:
        if item.city_id.value == city_id.value:
            return item
    return None


@dataclass(frozen=True, slots=True, repr=False)
class ActiveCityDisambiguation:
    """Validated active-city disambiguation facts for one selected catalog city."""

    selected_city: CityCatalogEntry
    active_cities: tuple[CityCatalogEntry, ...]
    exact_homonyms: tuple[CityCatalogEntry, ...] = field(init=False)
    has_other_active_homonym: bool = field(init=False)

    def __post_init__(self) -> None:
        try:
            if type(self) is not ActiveCityDisambiguation:
                raise SavedSearchValidationError(
                    "Exact ActiveCityDisambiguation type is required"
                )
            self._validate_and_populate()
        except SavedSearchValidationError as exc:
            raise exc from None

    def _validate_and_populate(self) -> None:
        selected = validate_city_catalog_entry(self.selected_city)
        active = validate_active_cities(self.active_cities)
        matched = _find_by_city_id(active, selected.city_id)
        if selected.status is CityStatus.ACTIVE:
            if matched is None or not _entries_match(selected, matched):
                raise SavedSearchValidationError(
                    "Active selected city is missing or inconsistent in catalog"
                )
        elif matched is not None:
            raise SavedSearchValidationError(
                "Inactive selected city cannot appear in active catalog"
            )
        exact_homonyms = tuple(
            item for item in active if item.name_ru == selected.name_ru
        )
        has_other = (
            len(exact_homonyms) > 1
            if selected.status is CityStatus.ACTIVE
            else bool(exact_homonyms)
        )
        object.__setattr__(self, "exact_homonyms", exact_homonyms)
        object.__setattr__(self, "has_other_active_homonym", has_other)


@_suppress_error_chain
def validate_city_disambiguation(
    selected_city: object, active_cities: object
) -> ActiveCityDisambiguation:
    """Validate selected city consistency and derive exact active homonyms."""
    return ActiveCityDisambiguation(
        selected_city=cast(CityCatalogEntry, selected_city),
        active_cities=cast(tuple[CityCatalogEntry, ...], active_cities),
    )

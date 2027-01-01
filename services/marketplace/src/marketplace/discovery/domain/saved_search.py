"""Non-coordinate saved search domain model, invariants and fallback summaries."""

from collections.abc import Iterable
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from enum import Enum
from types import MappingProxyType
from unicodedata import category
from uuid import UUID

from marketplace.discovery.domain.criteria import (
    KeywordFilter,
    PriceFilter,
    SearchCriteria,
)
from marketplace.discovery.domain.location import CityId
from marketplace.identity.domain.values import UserId
from marketplace.listings.domain.money import Currency, RentalPeriodUnit

MAX_ACTIVE_SAVED_SEARCHES_PER_OWNER = 10
MAX_SAVED_SEARCH_NAME_LENGTH = 80
_FORBIDDEN_TEXT_CATEGORIES = frozenset({"Cc", "Zl", "Zp", "Cs"})
_CURRENCY_LABELS: MappingProxyType[Currency, str] = MappingProxyType(
    {Currency.RUB: "₽", Currency.USD: "USD", Currency.EUR: "EUR"}
)
_PERIOD_UNIT_LABELS: MappingProxyType[RentalPeriodUnit, str] = MappingProxyType(
    {
        RentalPeriodUnit.HOUR: "час",
        RentalPeriodUnit.DAY: "день",
        RentalPeriodUnit.WEEK: "неделю",
        RentalPeriodUnit.MONTH: "месяц",
    }
)


class SavedSearchValidationError(ValueError):
    """A saved search field or invariant is invalid."""


class SavedSearchRadiusNotAuthorizedError(SavedSearchValidationError):
    """Saving radius search coordinates is not authorized under open policies."""


class SavedSearchQuotaExceededError(ValueError):
    """The owner already reached the maximum number of non-removed saved searches."""


class DuplicateSavedSearchError(ValueError):
    """An equivalent non-removed saved search already exists for this owner."""


@dataclass(frozen=True, slots=True)
class SavedSearchId:
    value: UUID

    def __post_init__(self) -> None:
        if type(self) is not SavedSearchId:
            raise SavedSearchValidationError("Exact SavedSearchId type is required")
        if type(self.value) is not UUID:
            raise SavedSearchValidationError("Saved search ID must be a UUID")


class SavedSearchValidity(Enum):
    VALID = "VALID"
    INVALIDATED_CITY_UNAVAILABLE = "INVALIDATED_CITY_UNAVAILABLE"


def _normalize_utc(timestamp: datetime, name: str) -> datetime:
    if not isinstance(timestamp, datetime) or timestamp.utcoffset() != timedelta(0):
        raise SavedSearchValidationError(f"{name} must be a UTC-aware timestamp")
    return timestamp.astimezone(UTC)


def _normalize_transition_time(value: datetime, *, label: str) -> datetime:
    """Freeze a verified UTC wall time before reconstructing the aggregate."""
    if type(value) is not datetime:
        raise SavedSearchValidationError(
            f"{label} timestamp must be an exact UTC datetime"
        )
    try:
        expected = datetime(
            value.year,
            value.month,
            value.day,
            value.hour,
            value.minute,
            value.second,
            value.microsecond,
            tzinfo=UTC,
        )
    except ValueError:
        raise SavedSearchValidationError(
            f"{label} timestamp has invalid calendar fields"
        ) from None
    # Observe the offset twice explicitly; astimezone could interpret a
    # later None as local time rather than exposing the inconsistency.
    for _ in range(2):
        try:
            offset = value.utcoffset()
        except Exception:
            raise SavedSearchValidationError(
                f"{label} timestamp has an invalid UTC timezone"
            ) from None
        if type(offset) is not timedelta or offset != timedelta(0):
            raise SavedSearchValidationError(
                f"{label} timestamp must be an exact UTC datetime"
            )
    return expected


def _owner_uuid_int(owner: UserId) -> int:
    """Extract a validated owner identity without trusting wrapper equality."""
    if type(owner) is not UserId:
        raise SavedSearchValidationError("An exact validated owner user ID is required")
    raw = getattr(owner, "value", None)
    if type(raw) is not UUID:
        raise SavedSearchValidationError("Owner user ID must contain an exact UUID")
    raw_int = getattr(raw, "int", None)
    if type(raw_int) is not int or not 0 <= raw_int < 1 << 128:
        raise SavedSearchValidationError("Owner user ID must contain a valid UUID")
    return raw_int


def _reuse_eligible(
    *,
    stored_owner: int,
    acting_owner: int,
    removed: bool,
    validity: object,
    operation_authorized: object,
) -> bool:
    """Decide reuse eligibility using only detached, validated owner scalars."""
    return (
        stored_owner == acting_owner
        and not removed
        and validity is SavedSearchValidity.VALID
        and operation_authorized is True
    )


def _has_forbidden_single_line_chars(text: str) -> bool:
    return any(category(char) in _FORBIDDEN_TEXT_CATEGORIES for char in text)


def normalize_saved_search_name(raw: str | None) -> str | None:
    """Validate an optional trimmed single-line name of 1 to 80 code points."""
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise SavedSearchValidationError("Saved search name must be a string")
    if _has_forbidden_single_line_chars(raw):
        raise SavedSearchValidationError(
            "Saved search name contains a forbidden character"
        )
    normalized = raw.strip()
    if not 1 <= len(normalized) <= MAX_SAVED_SEARCH_NAME_LENGTH:
        raise SavedSearchValidationError(
            "Saved search name must contain 1 to 80 characters"
        )
    return normalized


def _validate_saved_criteria_fields(criteria: SavedSearchCriteria) -> None:
    if criteria.price is not None and type(criteria.price) is not PriceFilter:
        raise SavedSearchValidationError("An exact validated price filter is required")
    if criteria.keyword is not None and type(criteria.keyword) is not KeywordFilter:
        raise SavedSearchValidationError(
            "An exact validated keyword filter is required"
        )
    if criteria.city_id is not None and type(criteria.city_id) is not CityId:
        raise SavedSearchValidationError("An exact validated city ID is required")


def _require_exact_saved_criteria(
    criteria: SavedSearchCriteria,
) -> SavedSearchCriteria:
    if type(criteria) is not SavedSearchCriteria:
        if getattr(criteria, "radius", None) is not None:
            raise SavedSearchRadiusNotAuthorizedError(
                "Saving radius search coordinates is not authorized"
            )
        raise SavedSearchValidationError(
            "Exact non-coordinate saved search criteria are required"
        )
    _validate_saved_criteria_fields(criteria)
    return criteria


@dataclass(frozen=True, slots=True, repr=False)
class SavedSearchCriteria:
    """Validated non-coordinate search criteria permitted for persistence."""

    price: PriceFilter | None = None
    keyword: KeywordFilter | None = None
    city_id: CityId | None = None

    def __post_init__(self) -> None:
        _require_exact_saved_criteria(self)

    @property
    def is_unfiltered(self) -> bool:
        _require_exact_saved_criteria(self)
        return self.price is None and self.keyword is None and self.city_id is None

    @classmethod
    def from_search_criteria(cls, criteria: SearchCriteria) -> SavedSearchCriteria:
        if cls is not SavedSearchCriteria:
            raise SavedSearchValidationError(
                "Exact SavedSearchCriteria type is required"
            )
        if isinstance(criteria, SearchCriteria) and criteria.radius is not None:
            raise SavedSearchRadiusNotAuthorizedError(
                "Saving radius search coordinates is not authorized"
            )
        if type(criteria) is not SearchCriteria:
            raise SavedSearchValidationError(
                "Exact validated search criteria are required"
            )
        return cls(criteria.price, criteria.keyword, criteria.city_id)

    def to_search_criteria(self) -> SearchCriteria:
        _require_exact_saved_criteria(self)
        return SearchCriteria(
            price=self.price, keyword=self.keyword, city_id=self.city_id
        )


def _coerce_saved_criteria(
    criteria: SearchCriteria | SavedSearchCriteria,
) -> SavedSearchCriteria:
    if type(criteria) is SavedSearchCriteria:
        return _require_exact_saved_criteria(criteria)
    if isinstance(criteria, SearchCriteria):
        return SavedSearchCriteria.from_search_criteria(criteria)
    return _require_exact_saved_criteria(criteria)


@dataclass(frozen=True, slots=True, repr=False)
class CanonicalSearchCriteriaKey:
    """Order-independent normalized predicate key for owner duplicate checks."""

    keyword_tokens: tuple[str, ...] | None
    city_id: CityId | None
    price: PriceFilter | None


def canonical_criteria_key(
    criteria: SavedSearchCriteria | SearchCriteria,
) -> CanonicalSearchCriteriaKey:
    """Compute the owner-scoped canonical equivalence key."""
    validated = _coerce_saved_criteria(criteria)
    keyword_tokens = (
        tuple(sorted(validated.keyword.tokens))
        if validated.keyword is not None
        else None
    )
    return CanonicalSearchCriteriaKey(
        keyword_tokens=keyword_tokens,
        city_id=validated.city_id,
        price=validated.price,
    )


@dataclass(frozen=True, slots=True, repr=False)
class SavedSearch:
    """Owner-bound non-coordinate saved search aggregate."""

    saved_search_id: SavedSearchId
    owner_user_id: UserId
    criteria: SavedSearchCriteria
    name: str | None
    alerts_enabled: bool
    created_at: datetime
    updated_at: datetime
    removed_at: datetime | None = None

    def __post_init__(self) -> None:
        if type(self) is not SavedSearch:
            raise SavedSearchValidationError("Exact SavedSearch type is required")
        if type(self.saved_search_id) is not SavedSearchId:
            raise SavedSearchValidationError("A validated saved search ID is required")
        if type(self.owner_user_id) is not UserId:
            raise SavedSearchValidationError("A validated owner user ID is required")
        _require_exact_saved_criteria(self.criteria)
        if type(self.alerts_enabled) is not bool:
            raise SavedSearchValidationError("Alerts flag must be a boolean")
        created = _normalize_utc(self.created_at, "Created timestamp")
        updated = _normalize_utc(self.updated_at, "Updated timestamp")
        if updated < created:
            raise SavedSearchValidationError(
                "Updated timestamp cannot precede created timestamp"
            )
        removed = self._validate_removed_at(created)
        object.__setattr__(self, "name", normalize_saved_search_name(self.name))
        object.__setattr__(self, "created_at", created)
        object.__setattr__(self, "updated_at", updated)
        object.__setattr__(self, "removed_at", removed)

    def _validate_removed_at(self, created: datetime) -> datetime | None:
        if self.removed_at is None:
            return None
        removed = _normalize_utc(self.removed_at, "Removed timestamp")
        if removed < created:
            raise SavedSearchValidationError(
                "Removed timestamp cannot precede created timestamp"
            )
        if self.alerts_enabled:
            raise SavedSearchValidationError(
                "Removed saved search cannot have alerts enabled"
            )
        return removed

    @classmethod
    def create(
        cls,
        *,
        saved_search_id: SavedSearchId,
        owner_user_id: UserId,
        criteria: SearchCriteria | SavedSearchCriteria,
        created_at: datetime,
        name: str | None = None,
    ) -> SavedSearch:
        """Create a new non-removed saved search with alerts OFF by default."""
        if cls is not SavedSearch:
            raise SavedSearchValidationError("Exact SavedSearch type is required")
        return cls(
            saved_search_id,
            owner_user_id,
            _coerce_saved_criteria(criteria),
            name,
            False,
            created_at,
            created_at,
            None,
        )

    @classmethod
    def restore(
        cls,
        *,
        saved_search_id: SavedSearchId,
        owner_user_id: UserId,
        criteria: SearchCriteria | SavedSearchCriteria,
        name: str | None,
        alerts_enabled: bool,
        created_at: datetime,
        updated_at: datetime,
        removed_at: datetime | None = None,
    ) -> SavedSearch:
        """Restore persisted state while enforcing all non-coordinate invariants."""
        if cls is not SavedSearch:
            raise SavedSearchValidationError("Exact SavedSearch type is required")
        return cls(
            saved_search_id,
            owner_user_id,
            _coerce_saved_criteria(criteria),
            name,
            alerts_enabled,
            created_at,
            updated_at,
            removed_at,
        )

    def criteria_for_reuse(
        self,
        *,
        owner_user_id: UserId,
        validity: SavedSearchValidity,
        operation_authorized: bool,
    ) -> SearchCriteria:
        """Reuse only when current authoritative decisions and ownership permit."""
        if not _reuse_eligible(
            stored_owner=_owner_uuid_int(self.owner_user_id),
            acting_owner=_owner_uuid_int(owner_user_id),
            removed=self.is_removed,
            validity=validity,
            operation_authorized=operation_authorized,
        ):
            raise SavedSearchValidationError("Saved search reuse is not authorized")
        return self.criteria.to_search_criteria()

    def opt_in_to_alerts(
        self,
        *,
        owner_user_id: UserId,
        validity: SavedSearchValidity,
        operation_authorized: bool,
        updated_at: datetime,
    ) -> SavedSearch:
        """Enable alerts using current authoritative validity and operation approval.

        The application supplies both decisions; this transition does not
        establish consent or delivery eligibility.
        """
        if _owner_uuid_int(self.owner_user_id) != _owner_uuid_int(owner_user_id):
            raise SavedSearchValidationError(
                "Saved search does not belong to the owner"
            )
        if self.is_removed:
            raise SavedSearchValidationError("Saved search is already removed")
        if validity is not SavedSearchValidity.VALID:
            raise SavedSearchValidationError("Saved search must be valid")
        if operation_authorized is not True:
            raise SavedSearchValidationError("Alert opt-in must be authorized")
        normalized_time = _normalize_transition_time(updated_at, label="Opt-in")
        if normalized_time < self.updated_at:
            raise SavedSearchValidationError(
                "Opt-in timestamp cannot precede updated timestamp"
            )
        if self.alerts_enabled:
            return self
        return replace(self, alerts_enabled=True, updated_at=normalized_time)

    def opt_out_of_alerts(
        self, *, owner_user_id: UserId, updated_at: datetime
    ) -> SavedSearch:
        """Disable matching alerts without removing the owner’s saved search."""
        if _owner_uuid_int(self.owner_user_id) != _owner_uuid_int(owner_user_id):
            raise SavedSearchValidationError(
                "Saved search does not belong to the owner"
            )
        if self.is_removed:
            raise SavedSearchValidationError("Saved search is already removed")
        normalized_time = _normalize_transition_time(updated_at, label="Opt-out")
        if normalized_time < self.updated_at:
            raise SavedSearchValidationError(
                "Opt-out timestamp cannot precede updated timestamp"
            )
        if not self.alerts_enabled:
            return self
        return replace(self, alerts_enabled=False, updated_at=normalized_time)

    def rename(
        self, *, owner_user_id: UserId, name: str | None, updated_at: datetime
    ) -> SavedSearch:
        """Return an immutable copy for a saved-search name edit."""
        if _owner_uuid_int(self.owner_user_id) != _owner_uuid_int(owner_user_id):
            raise SavedSearchValidationError(
                "Saved search does not belong to the owner"
            )
        if self.is_removed:
            raise SavedSearchValidationError("Saved search is already removed")
        normalized_time = _normalize_transition_time(updated_at, label="Edit")
        if normalized_time < self.updated_at:
            raise SavedSearchValidationError(
                "Edit timestamp cannot precede updated timestamp"
            )
        if name is not None and type(name) is not str:
            raise SavedSearchValidationError("Saved search name must be a string")
        return replace(self, name=name, updated_at=normalized_time)

    def remove(self, *, owner_user_id: UserId, removed_at: datetime) -> SavedSearch:
        """Return a logically removed copy of the saved search."""
        if _owner_uuid_int(self.owner_user_id) != _owner_uuid_int(owner_user_id):
            raise SavedSearchValidationError(
                "Saved search does not belong to the owner"
            )
        if self.is_removed:
            raise SavedSearchValidationError("Saved search is already removed")
        normalized_time = _normalize_transition_time(removed_at, label="Removal")
        if normalized_time < self.updated_at:
            raise SavedSearchValidationError(
                "Removal timestamp cannot precede updated timestamp"
            )
        return replace(
            self,
            alerts_enabled=False,
            updated_at=normalized_time,
            removed_at=normalized_time,
        )

    @property
    def is_removed(self) -> bool:
        return self.removed_at is not None

    @property
    def canonical_key(self) -> CanonicalSearchCriteriaKey:
        return canonical_criteria_key(self.criteria)


def _require_active_owned_record(record: SavedSearch, owner_user_id: UserId) -> None:
    if type(record) is not SavedSearch:
        raise SavedSearchValidationError("An exact validated saved search is required")
    _require_exact_saved_criteria(record.criteria)
    if record.owner_user_id != owner_user_id:
        raise SavedSearchValidationError("Saved search does not belong to the owner")
    if record.is_removed:
        raise SavedSearchValidationError(
            "Removed saved search cannot participate in active creation checks"
        )


def check_owner_creation_invariants(
    owner_user_id: UserId,
    existing_non_removed: Iterable[SavedSearch],
    candidate: SavedSearch,
) -> None:
    """Enforce owner-scoped canonical uniqueness (S3) and 10-search quota (S1)."""
    if type(owner_user_id) is not UserId:
        raise SavedSearchValidationError("A validated owner user ID is required")
    _require_active_owned_record(candidate, owner_user_id)
    active_records = tuple(existing_non_removed)
    for record in active_records:
        _require_active_owned_record(record, owner_user_id)
    candidate_key = candidate.canonical_key
    if any(record.canonical_key == candidate_key for record in active_records):
        raise DuplicateSavedSearchError("An equivalent saved search already exists")
    if len(active_records) >= MAX_ACTIVE_SAVED_SEARCHES_PER_OWNER:
        raise SavedSearchQuotaExceededError(
            "Maximum number of active saved searches reached"
        )


def _normalize_city_label(
    criteria: SavedSearchCriteria, city_label: str | None
) -> str | None:
    if city_label is None:
        return None
    if criteria.city_id is None:
        raise SavedSearchValidationError(
            "City label cannot be supplied without a city filter"
        )
    if not isinstance(city_label, str) or _has_forbidden_single_line_chars(city_label):
        raise SavedSearchValidationError("City label must be single-line text")
    normalized = city_label.strip()
    if not normalized:
        raise SavedSearchValidationError("City label must not be blank")
    return normalized


def _format_city_summary(city_label: str | None, *, city_unavailable: bool) -> str:
    if city_label is None:
        return "Недоступный город"
    if city_unavailable:
        return f"{city_label} (недоступен)"
    return city_label


def _format_price_summary(price: PriceFilter) -> str:
    currency = _CURRENCY_LABELS[price.currency]
    period = _PERIOD_UNIT_LABELS[price.period_unit]
    unit = f"{currency}/{period}"
    if price.min_amount is not None and price.max_amount is not None:
        return f"{price.min_amount:.2f}–{price.max_amount:.2f} {unit}"
    if price.min_amount is not None:
        return f"от {price.min_amount:.2f} {unit}"
    if price.max_amount is not None:
        return f"до {price.max_amount:.2f} {unit}"
    return unit


def format_saved_search_summary(
    criteria: SavedSearchCriteria,
    *,
    city_label: str | None = None,
    city_unavailable: bool = False,
) -> str:
    """Build a derived privacy-safe Russian summary for an unnamed saved search."""
    _require_exact_saved_criteria(criteria)
    if type(city_unavailable) is not bool:
        raise SavedSearchValidationError("City availability flag must be a boolean")
    normalized_city = _normalize_city_label(criteria, city_label)
    if criteria.is_unfiltered:
        return "Все объявления"
    parts: list[str] = []
    if criteria.keyword is not None:
        parts.append(f"«{' '.join(criteria.keyword.tokens)}»")
    if criteria.city_id is not None:
        parts.append(
            _format_city_summary(normalized_city, city_unavailable=city_unavailable)
        )
    if criteria.price is not None:
        parts.append(_format_price_summary(criteria.price))
    return " · ".join(parts)

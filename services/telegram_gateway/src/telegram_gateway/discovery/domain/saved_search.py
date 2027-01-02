"""Owner-inspection domain models for non-coordinate saved searches."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Context, Decimal
from enum import Enum, auto
from unicodedata import combining, normalize
from uuid import UUID

from telegram_gateway.discovery.domain.criteria import MAX_PRICE, single_line
from telegram_gateway.identity.contract import GatewayContractErrorCode
from telegram_gateway.listings.draft_values import (
    GatewayCurrency,
    GatewayRentalPeriodUnit,
)
from telegram_gateway.listings.lifecycle_contract import is_canonical_uuid

MAX_SAVED_SEARCH_NAME_LENGTH = 80
MAX_SAVED_SEARCHES_PER_OWNER = 10
_MAX_TELEGRAM_USER_ID = 2**63
_PRICE_CONTEXT = Context(prec=18)
_TERMINAL_ERROR_CODES = frozenset(
    {
        GatewayContractErrorCode.ACTOR_MISMATCH,
        GatewayContractErrorCode.FORBIDDEN,
    }
)


class SavedSearchValidity(Enum):
    VALID = "VALID"
    INVALIDATED_CITY_UNAVAILABLE = "INVALIDATED_CITY_UNAVAILABLE"


class SavedSearchScreen(Enum):
    REGISTRATION_REQUIRED = auto()
    LEGAL_UPDATE_REQUIRED = auto()
    LIST = auto()
    EMPTY_LIST = auto()
    DETAIL = auto()
    NOT_FOUND = auto()
    ERROR = auto()


@dataclass(frozen=True, slots=True, repr=False)
class SavedSearchCriteria:
    keyword_tokens: tuple[str, ...] | None = None
    city_id: UUID | None = None
    currency: GatewayCurrency | None = None
    period_unit: GatewayRentalPeriodUnit | None = None
    min_price: Decimal | None = None
    max_price: Decimal | None = None

    def __post_init__(self) -> None:
        _validate_criteria(self)


@dataclass(frozen=True, slots=True, repr=False)
class GatewaySavedSearch:
    saved_search_id: UUID
    owner_user_id: UUID
    criteria: SavedSearchCriteria
    name: str | None
    display_title: str
    alerts_enabled: bool
    validity: SavedSearchValidity
    city_label: str | None
    created_at: datetime
    updated_at: datetime

    def __post_init__(self) -> None:
        _, _, _, _, _, created, updated = _validate_record(self)
        object.__setattr__(self, "created_at", created)
        object.__setattr__(self, "updated_at", updated)


@dataclass(frozen=True, slots=True)
class SavedSearchActions:
    can_reuse: bool
    can_enable_alerts: bool
    can_disable_alerts: bool
    needs_criteria_correction: bool
    can_remove: bool

    def __post_init__(self) -> None:
        _validate_actions(self)


@dataclass(frozen=True, slots=True, repr=False)
class SavedSearchState:
    telegram_user_id: int
    owner_user_id: UUID
    selected_saved_search_id: UUID | None = None

    def __post_init__(self) -> None:
        _validate_state(self)


@dataclass(frozen=True, slots=True, repr=False)
class SavedSearchView:
    screen: SavedSearchScreen
    message: str
    state: SavedSearchState | None = None
    items: tuple[GatewaySavedSearch, ...] = ()
    selected: GatewaySavedSearch | None = None
    actions: SavedSearchActions | None = None
    error_code: GatewayContractErrorCode | None = None

    def __post_init__(self) -> None:
        if type(self) is not SavedSearchView:
            raise ValueError("Exact SavedSearchView type is required")
        screen = _require_declared_enum(self.screen, SavedSearchScreen, "Screen")
        _require_trimmed_single_line(self.message, "View message")
        state_parts = None if self.state is None else _validate_state(self.state)
        if screen is SavedSearchScreen.LIST:
            _validate_list_view(self, state_parts)
        elif screen is SavedSearchScreen.DETAIL:
            _validate_detail_view(self, state_parts)
        elif screen is SavedSearchScreen.ERROR:
            _validate_error_view(self, state_parts)
        else:
            _validate_non_payload_view(self, screen, state_parts)


def _read_slot(obj: object, name: str, label: str) -> object:
    try:
        return object.__getattribute__(obj, name)
    except AttributeError:
        raise ValueError(f"{label} is missing {name}") from None


def _require_declared_enum[E: Enum](value: object, enum_cls: type[E], label: str) -> E:
    if type(value) is enum_cls:
        for member in enum_cls:
            if value is member:
                return member
    raise ValueError(f"{label} must be a declared {enum_cls.__name__}")


def _require_uuid(value: object, label: str) -> UUID:
    if type(value) is not UUID or not is_canonical_uuid(value):
        raise ValueError(f"{label} must be a canonical UUID")
    return value


def _require_bool(value: object, label: str) -> bool:
    if type(value) is not bool:
        raise ValueError(f"{label} must be a bool")
    return value


def _require_trimmed_single_line(value: object, label: str) -> str:
    if (
        type(value) is not str
        or not value
        or value != value.strip()
        or not single_line(value)
    ):
        raise ValueError(f"{label} must be trimmed non-empty single-line text")
    return value


def _require_optional_name(value: object) -> str | None:
    if value is None:
        return None
    checked = _require_trimmed_single_line(value, "Saved search name")
    if len(checked) > MAX_SAVED_SEARCH_NAME_LENGTH:
        raise ValueError("Saved search name exceeds 80 characters")
    return checked


def _normalize_token(text: str) -> str:
    folded = normalize("NFC", text).casefold()
    return normalize("NFC", folded).replace("ё", "е")


def _restore_combining_io_preimage(token: str) -> str:
    chars = list(token)
    last = len(chars) - 1
    for index, char in enumerate(chars):
        if char == "е" and index < last and combining(chars[index + 1]) != 0:
            chars[index] = "ё"
    return "".join(chars)


def _validate_keyword_token(token: object) -> str:
    if (
        type(token) is not str
        or not token
        or not single_line(token)
        or any(ch.isspace() for ch in token)
    ):
        raise ValueError("Keyword token is invalid")
    if _normalize_token(token) == token:
        return token
    if "ё" not in token:
        candidate = _restore_combining_io_preimage(token)
        if candidate != token and _normalize_token(candidate) == token:
            return token
    raise ValueError("Keyword token is not canonically normalized")


def _validate_keyword_tokens(tokens: object) -> tuple[str, ...] | None:
    if tokens is None:
        return None
    if type(tokens) is not tuple or not 1 <= len(tokens) <= 8:
        raise ValueError("Keyword tokens must be a tuple of 1 to 8 tokens")
    checked = tuple(_validate_keyword_token(token) for token in tokens)
    if len(set(checked)) != len(checked) or len(" ".join(checked)) > 100:
        raise ValueError("Keyword tokens violate uniqueness or length")
    return checked


def _validate_price_bound(value: object, label: str) -> Decimal | None:
    if value is None:
        return None
    if type(value) is not Decimal or not value.is_finite():
        raise ValueError(f"{label} must be a finite exact Decimal")
    if not Decimal(0) <= value <= MAX_PRICE:
        raise ValueError(f"{label} is outside allowed monetary bounds")
    raw_tuple = value.as_tuple()
    if raw_tuple.exponent != -2:
        raise ValueError(f"{label} must have exactly two decimal places")
    expected = (
        Decimal("0.00")
        if value.is_zero()
        else value.quantize(Decimal("0.01"), context=_PRICE_CONTEXT)
    )
    if raw_tuple != expected.as_tuple():
        raise ValueError(f"{label} must be canonically normalized")
    return value


def _validate_price_fields(
    currency: object,
    period_unit: object,
    min_price: object,
    max_price: object,
) -> tuple[
    GatewayCurrency | None,
    GatewayRentalPeriodUnit | None,
    Decimal | None,
    Decimal | None,
]:
    if (
        currency is None
        and period_unit is None
        and min_price is None
        and max_price is None
    ):
        return None, None, None, None
    checked_cur = _require_declared_enum(currency, GatewayCurrency, "Currency")
    checked_unit = _require_declared_enum(
        period_unit, GatewayRentalPeriodUnit, "Rental period unit"
    )
    low = _validate_price_bound(min_price, "Minimum price")
    high = _validate_price_bound(max_price, "Maximum price")
    if low is not None and high is not None and low > high:
        raise ValueError("Minimum price cannot exceed maximum price")
    return checked_cur, checked_unit, low, high


def _validate_utc_timestamp(value: object, label: str) -> datetime:
    if type(value) is not datetime:
        raise ValueError(f"{label} must be an exact UTC datetime")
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
        raise ValueError(f"{label} has an invalid UTC timezone") from None
    if type(offset) is not timedelta or offset != timedelta(0):
        raise ValueError(f"{label} must be an exact UTC datetime")
    try:
        converted = value.astimezone(UTC)
    except Exception:
        raise ValueError(f"{label} has an invalid UTC timezone") from None
    if (
        type(converted) is not datetime
        or converted.tzinfo is not UTC
        or converted != expected_utc
    ):
        raise ValueError(f"{label} has an inconsistent UTC timezone")
    return expected_utc


def _validate_criteria(
    value: object,
) -> tuple[
    tuple[str, ...] | None,
    UUID | None,
    GatewayCurrency | None,
    GatewayRentalPeriodUnit | None,
    Decimal | None,
    Decimal | None,
]:
    if type(value) is not SavedSearchCriteria:
        raise ValueError("Exact SavedSearchCriteria type is required")
    tokens = _validate_keyword_tokens(
        _read_slot(value, "keyword_tokens", "SavedSearchCriteria")
    )
    raw_city = _read_slot(value, "city_id", "SavedSearchCriteria")
    city_id = None if raw_city is None else _require_uuid(raw_city, "City ID")
    cur, unit, low, high = _validate_price_fields(
        _read_slot(value, "currency", "SavedSearchCriteria"),
        _read_slot(value, "period_unit", "SavedSearchCriteria"),
        _read_slot(value, "min_price", "SavedSearchCriteria"),
        _read_slot(value, "max_price", "SavedSearchCriteria"),
    )
    return tokens, city_id, cur, unit, low, high


def _canonical_criteria_key(
    parts: tuple[
        tuple[str, ...] | None,
        UUID | None,
        GatewayCurrency | None,
        GatewayRentalPeriodUnit | None,
        Decimal | None,
        Decimal | None,
    ],
) -> tuple[object, ...]:
    tokens, city_id, cur, unit, low, high = parts
    return (
        frozenset(tokens) if tokens is not None else None,
        city_id.int if city_id is not None else None,
        cur,
        unit,
        low,
        high,
    )


def _validate_city_and_validity(
    city_id: UUID | None, validity: object, city_label: object
) -> SavedSearchValidity:
    checked = _require_declared_enum(validity, SavedSearchValidity, "Validity")
    if city_id is None:
        if city_label is not None or checked is not SavedSearchValidity.VALID:
            raise ValueError("Non-city saved search must be valid without a city label")
        return checked
    if city_label is None:
        if checked is SavedSearchValidity.VALID:
            raise ValueError("Valid city saved search requires a city label")
        return checked
    _require_trimmed_single_line(city_label, "City label")
    return checked


def _validate_record(
    value: object, *, require_canonical_utc: bool = False
) -> tuple[
    UUID, UUID, tuple[object, ...], bool, SavedSearchValidity, datetime, datetime
]:
    if type(value) is not GatewaySavedSearch:
        raise ValueError("Exact GatewaySavedSearch type is required")
    sid = _require_uuid(
        _read_slot(value, "saved_search_id", "GatewaySavedSearch"), "Saved search ID"
    )
    owner = _require_uuid(
        _read_slot(value, "owner_user_id", "GatewaySavedSearch"), "Owner user ID"
    )
    parts = _validate_criteria(_read_slot(value, "criteria", "GatewaySavedSearch"))
    _require_optional_name(_read_slot(value, "name", "GatewaySavedSearch"))
    _require_trimmed_single_line(
        _read_slot(value, "display_title", "GatewaySavedSearch"), "Display title"
    )
    alerts = _require_bool(
        _read_slot(value, "alerts_enabled", "GatewaySavedSearch"), "Alerts flag"
    )
    validity = _validate_city_and_validity(
        parts[1],
        _read_slot(value, "validity", "GatewaySavedSearch"),
        _read_slot(value, "city_label", "GatewaySavedSearch"),
    )
    created = _validate_utc_timestamp(
        _read_slot(value, "created_at", "GatewaySavedSearch"), "Created timestamp"
    )
    updated = _validate_utc_timestamp(
        _read_slot(value, "updated_at", "GatewaySavedSearch"), "Updated timestamp"
    )
    if updated < created:
        raise ValueError("Updated timestamp cannot precede created timestamp")
    if require_canonical_utc and (
        value.created_at.tzinfo is not UTC or value.updated_at.tzinfo is not UTC
    ):
        raise ValueError("Nested saved search timestamps must use canonical UTC")
    return (
        sid,
        owner,
        _canonical_criteria_key(parts),
        alerts,
        validity,
        created,
        updated,
    )


def _validate_actions(value: object) -> tuple[bool, bool, bool, bool, bool]:
    if type(value) is not SavedSearchActions:
        raise ValueError("Exact SavedSearchActions type is required")
    return (
        _require_bool(
            _read_slot(value, "can_reuse", "SavedSearchActions"), "can_reuse"
        ),
        _require_bool(
            _read_slot(value, "can_enable_alerts", "SavedSearchActions"),
            "can_enable_alerts",
        ),
        _require_bool(
            _read_slot(value, "can_disable_alerts", "SavedSearchActions"),
            "can_disable_alerts",
        ),
        _require_bool(
            _read_slot(value, "needs_criteria_correction", "SavedSearchActions"),
            "needs_criteria_correction",
        ),
        _require_bool(
            _read_slot(value, "can_remove", "SavedSearchActions"), "can_remove"
        ),
    )


def _expected_actions(
    validity: SavedSearchValidity, alerts_enabled: bool
) -> tuple[bool, bool, bool, bool, bool]:
    is_valid = validity is SavedSearchValidity.VALID
    return (
        is_valid,
        is_valid and not alerts_enabled,
        alerts_enabled,
        not is_valid,
        True,
    )


def _validate_state(value: object) -> tuple[int, UUID, UUID | None]:
    if type(value) is not SavedSearchState:
        raise ValueError("Exact SavedSearchState type is required")
    raw_uid = _read_slot(value, "telegram_user_id", "SavedSearchState")
    if type(raw_uid) is not int or not 0 < raw_uid < _MAX_TELEGRAM_USER_ID:
        raise ValueError("Telegram user ID must be a positive signed 64-bit int")
    owner = _require_uuid(
        _read_slot(value, "owner_user_id", "SavedSearchState"), "Owner user ID"
    )
    raw_selected = _read_slot(value, "selected_saved_search_id", "SavedSearchState")
    selected = (
        None
        if raw_selected is None
        else _require_uuid(raw_selected, "Selected saved search ID")
    )
    return raw_uid, owner, selected


def _require_empty_items(items: object) -> None:
    if type(items) is not tuple or items != ():
        raise ValueError("Non-list view requires an exact empty items tuple")


def _validate_list_view(
    view: SavedSearchView, state_parts: tuple[int, UUID, UUID | None] | None
) -> None:
    if (
        state_parts is None
        or state_parts[2] is not None
        or view.selected is not None
        or view.actions is not None
        or view.error_code is not None
    ):
        raise ValueError("LIST view has invalid state or unexpected payload fields")
    if (
        type(view.items) is not tuple
        or not 1 <= len(view.items) <= MAX_SAVED_SEARCHES_PER_OWNER
    ):
        raise ValueError("LIST view requires 1 to 10 saved searches")
    seen_ids: set[UUID] = set()
    seen_keys: set[tuple[object, ...]] = set()
    expected_owner = state_parts[1]
    for item in view.items:
        sid, owner, key, *_ = _validate_record(item, require_canonical_utc=True)
        if owner != expected_owner:
            raise ValueError("LIST view item does not belong to state owner")
        if sid in seen_ids or key in seen_keys:
            raise ValueError("LIST view contains duplicate ID or canonical criteria")
        seen_ids.add(sid)
        seen_keys.add(key)


def _validate_detail_view(
    view: SavedSearchView, state_parts: tuple[int, UUID, UUID | None] | None
) -> None:
    _require_empty_items(view.items)
    if state_parts is None or view.error_code is not None:
        raise ValueError("DETAIL view requires state and no error_code")
    sid, owner, _, alerts, validity, *_ = _validate_record(
        view.selected, require_canonical_utc=True
    )
    if owner != state_parts[1] or state_parts[2] != sid:
        raise ValueError("DETAIL view state does not match selected saved search")
    if _validate_actions(view.actions) != _expected_actions(validity, alerts):
        raise ValueError("DETAIL view actions do not match selected saved search")


def _validate_error_view(
    view: SavedSearchView, state_parts: tuple[int, UUID, UUID | None] | None
) -> None:
    _require_empty_items(view.items)
    if view.selected is not None or view.actions is not None:
        raise ValueError("ERROR view cannot carry protected record or actions")
    code = _require_declared_enum(
        view.error_code, GatewayContractErrorCode, "Error code"
    )
    if code in _TERMINAL_ERROR_CODES and state_parts is not None:
        raise ValueError("Terminal error view cannot retain state")


def _validate_non_payload_view(
    view: SavedSearchView,
    screen: SavedSearchScreen,
    state_parts: tuple[int, UUID, UUID | None] | None,
) -> None:
    _require_empty_items(view.items)
    if (
        view.selected is not None
        or view.actions is not None
        or view.error_code is not None
    ):
        raise ValueError(f"{screen.name} view cannot carry payload or error_code")
    if screen is SavedSearchScreen.EMPTY_LIST:
        if state_parts is None or state_parts[2] is not None:
            raise ValueError("EMPTY_LIST view requires state without selection")
        return
    if screen is SavedSearchScreen.NOT_FOUND:
        if state_parts is not None and state_parts[2] is not None:
            raise ValueError("NOT_FOUND view cannot retain a selected saved search")
        return
    if state_parts is not None:
        raise ValueError(f"{screen.name} view cannot retain state")

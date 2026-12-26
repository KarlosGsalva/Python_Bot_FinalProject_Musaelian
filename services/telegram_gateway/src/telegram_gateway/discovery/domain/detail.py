"""Public listing-detail projection and actor-bound channel deep-link views."""

from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from decimal import Decimal
from enum import Enum, auto
from unicodedata import category
from uuid import UUID

from telegram_gateway.discovery.domain import results as res
from telegram_gateway.discovery.domain.criteria import single_line, valid_amount
from telegram_gateway.identity.contract import GatewayContractErrorCode as ErrorCode
from telegram_gateway.identity.contract import GatewayTelegramActor
from telegram_gateway.identity.domain import navigation as nav
from telegram_gateway.listings import draft_values as vals
from telegram_gateway.listings.lifecycle_contract import is_canonical_uuid
from telegram_gateway.listings.lifecycle_response_fields import reject_malformed
from telegram_gateway.listings.lifecycle_validation import is_valid_actor

_MAX_UID = 2**63
_FORBIDDEN = frozenset({"Cc", "Zl", "Zp", "Cs"})
_FALLBACK_ERROR = "Сервис временно недоступен. Попробуйте позже."
_ERROR_MESSAGES = {
    ErrorCode.VALIDATION_ERROR: "Проверьте введённые данные и повторите попытку.",
    ErrorCode.ACTOR_MISMATCH: "Не удалось подтвердить вашу личность. Откройте ссылку заново.",
    ErrorCode.FORBIDDEN: "У вас нет доступа к этому действию.",
    ErrorCode.CONFLICT: "Данные изменились. Повторите попытку.",
    ErrorCode.RATE_LIMITED: "Слишком много попыток. Попробуйте позже.",
    ErrorCode.INVALID_RESPONSE: "Не удалось проверить данные. Попробуйте позже.",
}


def valid_telegram_user_id(value: object) -> bool:
    return type(value) is int and 0 < value < _MAX_UID


def _trimmed(value: str, low: int, high: int, *, multi: bool = False) -> bool:
    if (
        type(value) is not str
        or value != value.strip()
        or not low <= len(value) <= high
    ):
        return False
    if not multi:
        return single_line(value)
    return all(ch in "\n\t" or category(ch) not in _FORBIDDEN for ch in value)


def _valid_photos(positions: tuple[int, ...]) -> bool:
    return (
        type(positions) is tuple
        and len(positions) <= res.MAX_PHOTO_COUNT
        and all(type(p) is int for p in positions)
        and positions == tuple(range(len(positions)))
    )


def _valid_timestamps(created_at: datetime, updated_at: datetime) -> bool:
    zero = timedelta(0)
    return (
        type(created_at) is datetime
        and type(updated_at) is datetime
        and created_at.utcoffset() == zero
        and updated_at.utcoffset() == zero
        and updated_at >= created_at
    )


@dataclass(frozen=True, slots=True, repr=False)
class PublicListingDetail:
    """Gateway-local SRC-007 projection without private coordinates or contacts."""

    listing_id: UUID
    title: str
    description: str
    rental_terms: str
    category: vals.GatewayListingCategory
    amount: Decimal
    currency: vals.GatewayCurrency
    period_unit: vals.GatewayRentalPeriodUnit
    city_label: str
    photo_positions: tuple[int, ...]
    contact_mode: vals.GatewayContactMode
    created_at: datetime
    updated_at: datetime

    @reject_malformed
    def valid_for(self, expected_listing_id: UUID) -> bool:
        return (
            type(self) is PublicListingDetail
            and is_canonical_uuid(expected_listing_id)
            and is_canonical_uuid(self.listing_id)
            and self.listing_id == expected_listing_id
            and _trimmed(self.title, res.MIN_TITLE_LENGTH, res.MAX_TITLE_LENGTH)
            and _trimmed(self.description, 10, 4000, multi=True)
            and _trimmed(self.rental_terms, 1, 2000, multi=True)
            and _trimmed(self.city_label, 1, res.MAX_CITY_LABEL_LENGTH)
            and type(self.category) is vals.GatewayListingCategory
            and valid_amount(self.amount)
            and type(self.currency) is vals.GatewayCurrency
            and type(self.period_unit) is vals.GatewayRentalPeriodUnit
            and _valid_photos(self.photo_positions)
            and type(self.contact_mode) is vals.GatewayContactMode
            and _valid_timestamps(self.created_at, self.updated_at)
        )


@dataclass(frozen=True, slots=True, repr=False)
class DeepLinkContinuationState:
    """Actor-bound continuation state storing zero cached authorization."""

    telegram_user_id: int
    listing_id: UUID

    def __post_init__(self) -> None:
        if not valid_telegram_user_id(self.telegram_user_id):
            raise ValueError("Expected a positive signed 64-bit Telegram user ID")
        if not is_canonical_uuid(self.listing_id):
            raise ValueError("Expected a canonical listing UUID")

    @reject_malformed
    def belongs_to(self, actor: object) -> bool:
        return (
            type(actor) is GatewayTelegramActor
            and is_valid_actor(actor)
            and is_valid_continuation_state(self)
            and valid_telegram_user_id(actor.telegram_user_id)
            and valid_telegram_user_id(self.telegram_user_id)
            and self.telegram_user_id == actor.telegram_user_id
        )


@reject_malformed
def is_valid_continuation_state(state: object) -> bool:
    return (
        type(state) is DeepLinkContinuationState
        and valid_telegram_user_id(state.telegram_user_id)
        and is_canonical_uuid(state.listing_id)
        and replace(state) == state
    )


class ChannelDeepLinkScreen(Enum):
    REGISTRATION_REQUIRED = auto()
    LEGAL_UPDATE_REQUIRED = auto()
    LISTING_DETAIL = auto()
    LISTING_UNAVAILABLE = auto()
    ERROR = auto()


_Nav = nav.NavigationScreen
_EXPECTED_NAV_SCREEN = {
    ChannelDeepLinkScreen.REGISTRATION_REQUIRED: _Nav.REGISTRATION_REQUIRED,
    ChannelDeepLinkScreen.LEGAL_UPDATE_REQUIRED: _Nav.LEGAL_UPDATE_REQUIRED,
    ChannelDeepLinkScreen.ERROR: _Nav.ERROR,
}
_TERMINAL_LISTING_SCREENS = frozenset(
    {ChannelDeepLinkScreen.LISTING_DETAIL, ChannelDeepLinkScreen.LISTING_UNAVAILABLE}
)


def _valid_option(option: object) -> bool:
    return (
        type(option) is nav.NavigationOption
        and type(option.action) is nav.NavigationAction
        and single_line(option.label)
        and bool(option.label.strip())
    )


def matches_optional_link(value: object, expected: str | None) -> bool:
    return value is None or (
        expected is not None and type(value) is str and value == expected
    )


@reject_malformed
def is_valid_entry_header(view: object) -> bool:
    return (
        type(view) is nav.EntryNavigationView
        and type(view.screen) is _Nav
        and single_line(view.message)
        and bool(view.message.strip())
        and type(view.options) is tuple
        and all(_valid_option(option) for option in view.options)
    )


@reject_malformed
def is_valid_nested_entry_view(view: object, *, expected_link: str | None) -> bool:
    if type(view) is not nav.EntryNavigationView or not is_valid_entry_header(view):
        return False
    if (
        view.screen is _Nav.MAIN_MENU
        or view.user is not None
        or view.resume_deep_link is not None
        or not matches_optional_link(view.pending_deep_link, expected_link)
    ):
        return False
    if view.screen is _Nav.ERROR:
        return type(view.error_code) is ErrorCode
    return view.error_code is None


def _valid_nested_entry(view: ChannelDeepLinkView) -> bool:
    ev = view.entry_view
    if ev is None:
        return True
    expected_nav = _EXPECTED_NAV_SCREEN.get(view.screen)
    expected_link = (
        str(view.continuation.listing_id) if view.continuation is not None else None
    )
    return (
        expected_nav is not None
        and is_valid_nested_entry_view(ev, expected_link=expected_link)
        and ev.screen is expected_nav
        and ev.error_code is view.error_code
    )


@dataclass(frozen=True, slots=True, repr=False)
class ChannelDeepLinkView:
    """User-facing channel deep-link view without profile or raw contact data."""

    screen: ChannelDeepLinkScreen
    message: str
    entry_view: nav.EntryNavigationView | None = None
    detail: PublicListingDetail | None = None
    continuation: DeepLinkContinuationState | None = None
    error_code: ErrorCode | None = None

    def __post_init__(self) -> None:
        if (
            type(self.screen) is not ChannelDeepLinkScreen
            or not single_line(self.message)
            or not self.message.strip()
        ):
            raise ValueError("Invalid channel deep-link view header")
        is_detail = self.screen is ChannelDeepLinkScreen.LISTING_DETAIL
        if is_detail != (type(self.detail) is PublicListingDetail) or (
            not is_detail and self.detail is not None
        ):
            raise ValueError("Detail is allowed only on LISTING_DETAIL")
        cont = self.continuation
        if cont is not None and not is_valid_continuation_state(cont):
            raise ValueError("Invalid deep-link continuation state")
        if cont is not None and self.screen in _TERMINAL_LISTING_SCREENS:
            raise ValueError("Terminal listing views cannot retain continuation")
        is_err = self.screen is ChannelDeepLinkScreen.ERROR
        if is_err != (type(self.error_code) is ErrorCode) or (
            not is_err and self.error_code is not None
        ):
            raise ValueError("error_code is allowed only on ERROR views")
        if not _valid_nested_entry(self):
            raise ValueError("Invalid or uncleared nested entry navigation view")


def clear_entry_continuation(
    entry_view: nav.EntryNavigationView | None,
) -> nav.EntryNavigationView | None:
    if entry_view is None:
        return None
    return replace(entry_view, pending_deep_link=None, resume_deep_link=None)


def unavailable_view() -> ChannelDeepLinkView:
    return ChannelDeepLinkView(
        ChannelDeepLinkScreen.LISTING_UNAVAILABLE, "Объявление сейчас недоступно."
    )


def detail_forbidden_view(state: DeepLinkContinuationState) -> ChannelDeepLinkView:
    return ChannelDeepLinkView(
        ChannelDeepLinkScreen.ERROR,
        "Не удалось открыть объявление. Повторите вход и попробуйте снова.",
        continuation=state,
        error_code=ErrorCode.FORBIDDEN,
    )


def error_view(
    code: ErrorCode,
    *,
    continuation: DeepLinkContinuationState | None = None,
    entry_view: nav.EntryNavigationView | None = None,
) -> ChannelDeepLinkView:
    entry = clear_entry_continuation(entry_view) if continuation is None else entry_view
    msg = (
        entry.message
        if entry is not None
        else _ERROR_MESSAGES.get(code, _FALLBACK_ERROR)
    )
    return ChannelDeepLinkView(
        ChannelDeepLinkScreen.ERROR,
        msg,
        entry_view=entry,
        continuation=continuation,
        error_code=code,
    )

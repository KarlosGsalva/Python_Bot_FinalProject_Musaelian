"""Russian entry navigation based on the latest identity response."""

import re
from dataclasses import dataclass
from enum import Enum, auto
from typing import TypeGuard
from unicodedata import category
from uuid import UUID, SafeUUID

from telegram_gateway.identity.contract import (
    GatewayAdminPermission,
    GatewayContractErrorCode,
    GatewayEntryResponse,
    GatewayRegistrationState,
    GatewayUserSummary,
)


class NavigationScreen(Enum):
    REGISTRATION_REQUIRED = auto()
    LEGAL_UPDATE_REQUIRED = auto()
    MAIN_MENU = auto()
    ERROR = auto()


class NavigationAction(Enum):
    START_REGISTRATION = auto()
    UPDATE_LEGAL_RECORDS = auto()
    VIEW_TERMS = auto()
    VIEW_PRIVACY_NOTICE = auto()
    VIEW_HELP = auto()
    RETRY_ENTRY = auto()
    SEARCH_LISTINGS = auto()
    MY_LISTINGS = auto()
    MY_INQUIRIES = auto()
    MY_RENTALS = auto()
    MY_PROFILE = auto()
    ADMIN_MODERATE_LISTINGS = auto()
    ADMIN_MODERATE_REVIEWS = auto()
    ADMIN_RESOLVE_DISPUTES = auto()
    ADMIN_HANDLE_SAFETY_REPORTS = auto()
    ADMIN_PRIVATE_FEEDBACK = auto()
    ADMIN_DISPUTE_FALLBACK = auto()
    ADMIN_MANAGE_MODERATORS = auto()


@dataclass(frozen=True, slots=True)
class NavigationOption:
    action: NavigationAction
    label: str


@dataclass(frozen=True, slots=True)
class EntryNavigationView:
    """Resuming a link still requires Marketplace eligibility and authorization checks."""

    screen: NavigationScreen
    message: str
    options: tuple[NavigationOption, ...]
    pending_deep_link: str | None = None
    resume_deep_link: str | None = None
    user: GatewayUserSummary | None = None
    error_code: GatewayContractErrorCode | None = None


_HELP = NavigationOption(NavigationAction.VIEW_HELP, "Помощь")
_DOCUMENTS = (
    NavigationOption(NavigationAction.VIEW_TERMS, "Условия использования"),
    NavigationOption(
        NavigationAction.VIEW_PRIVACY_NOTICE, "Уведомление о конфиденциальности"
    ),
)
_REGISTER = NavigationOption(NavigationAction.START_REGISTRATION, "Зарегистрироваться")
_UPDATE = NavigationOption(
    NavigationAction.UPDATE_LEGAL_RECORDS, "Ознакомиться с изменениями"
)
_RETRY = NavigationOption(NavigationAction.RETRY_ENTRY, "Повторить вход")
_MAIN_OPTIONS = (
    NavigationOption(NavigationAction.SEARCH_LISTINGS, "Поиск объявлений"),
    NavigationOption(NavigationAction.MY_LISTINGS, "Мои объявления"),
    NavigationOption(NavigationAction.MY_INQUIRIES, "Мои запросы"),
    NavigationOption(NavigationAction.MY_RENTALS, "Мои аренды"),
    NavigationOption(NavigationAction.MY_PROFILE, "Мой профиль"),
    _HELP,
)
_ADMIN_OPTIONS = {
    GatewayAdminPermission.MODERATE_LISTINGS: NavigationOption(
        NavigationAction.ADMIN_MODERATE_LISTINGS, "Модерация объявлений"
    ),
    GatewayAdminPermission.MODERATE_REVIEWS: NavigationOption(
        NavigationAction.ADMIN_MODERATE_REVIEWS, "Модерация отзывов"
    ),
    GatewayAdminPermission.RESOLVE_DISPUTES: NavigationOption(
        NavigationAction.ADMIN_RESOLVE_DISPUTES, "Рассмотрение споров"
    ),
    GatewayAdminPermission.HANDLE_SAFETY_REPORTS: NavigationOption(
        NavigationAction.ADMIN_HANDLE_SAFETY_REPORTS,
        "Жалобы на нарушения безопасности и конфиденциальности",
    ),
    GatewayAdminPermission.ACCESS_PRIVATE_BOT_FEEDBACK: NavigationOption(
        NavigationAction.ADMIN_PRIVATE_FEEDBACK, "Частные отзывы о боте"
    ),
    GatewayAdminPermission.PERFORM_DISPUTE_FALLBACK: NavigationOption(
        NavigationAction.ADMIN_DISPUTE_FALLBACK,
        "Резервное уведомление о решении по спору",
    ),
    GatewayAdminPermission.MANAGE_MODERATORS: NavigationOption(
        NavigationAction.ADMIN_MANAGE_MODERATORS, "Права модераторов"
    ),
}
_ERROR_MESSAGES = {
    GatewayContractErrorCode.VALIDATION_ERROR: (
        "Введите имя в одну строку (от 1 до 100 символов). Проверьте, что вы приняли "
        "условия использования и подтвердили ознакомление с уведомлением "
        "о конфиденциальности."
    ),
    GatewayContractErrorCode.UNAUTHORIZED_SERVICE: "Вход временно недоступен. Попробуйте позже.",
    GatewayContractErrorCode.ACTOR_MISMATCH: "Не удалось подтвердить вашу личность. Повторите вход.",
    GatewayContractErrorCode.LEGAL_RECORDS_REQUIRED: (
        "Повторите вход, чтобы ознакомиться с актуальными документами."
    ),
    GatewayContractErrorCode.FORBIDDEN: "У вас нет доступа к этому действию.",
    GatewayContractErrorCode.UNREGISTERED: "Повторите вход, чтобы зарегистрироваться.",
    GatewayContractErrorCode.NOT_FOUND: "Запрошенные данные недоступны.",
    GatewayContractErrorCode.DUPLICATE_REGISTRATION: "Вы уже зарегистрированы. Повторите вход.",
    GatewayContractErrorCode.CONFLICT: "Данные изменились. Повторите вход.",
    GatewayContractErrorCode.RATE_LIMITED: "Слишком много попыток. Попробуйте позже.",
    GatewayContractErrorCode.UNAVAILABLE: "Сервис временно недоступен. Попробуйте позже.",
    GatewayContractErrorCode.INVALID_RESPONSE: (
        "Не удалось проверить данные учётной записи. Повторите вход."
    ),
}


_FORBIDDEN_TEXT = frozenset({"Cc", "Zl", "Zp", "Cs"})
_USERNAME_RE = re.compile(r"[A-Za-z0-9_]+")


def _is_canonical_uuid(value: object) -> bool:
    if type(value) is not UUID:
        return False
    try:
        integer, safe = value.int, value.is_safe
    except AttributeError:
        return False
    return type(integer) is int and 0 <= integer < 2**128 and type(safe) is SafeUUID


def is_valid_user_summary(user: object) -> TypeGuard[GatewayUserSummary]:
    if type(user) is not GatewayUserSummary:
        return False
    try:
        uid = user.user_id
        name = user.display_name
        username = user.telegram_username
        is_super = user.is_super_moderator
        permissions = user.permissions
    except AttributeError:
        return False
    valid_name = (
        type(name) is str
        and bool(name.strip())
        and len(name) <= 100
        and all(category(ch) not in _FORBIDDEN_TEXT for ch in name)
    )
    valid_username = username is None or (
        type(username) is str and bool(_USERNAME_RE.fullmatch(username))
    )
    return (
        _is_canonical_uuid(uid)
        and valid_name
        and valid_username
        and type(is_super) is bool
        and type(permissions) is frozenset
        and all(type(item) is GatewayAdminPermission for item in permissions)
    )


def _unpack_entry_response(response: object) -> tuple[object, object]:
    if type(response) is not GatewayEntryResponse:
        return None, None
    try:
        return response.state, response.user
    except AttributeError:
        return None, None


def sanitize_deep_link(raw: str | None) -> str | None:
    if type(raw) is not str:
        return None
    token = raw.strip()
    return token if re.fullmatch(r"[A-Za-z0-9_-]{1,64}", token) else None


def build_error_view(
    code: GatewayContractErrorCode, *, pending_deep_link: str | None = None
) -> EntryNavigationView:
    safe_code = (
        code
        if type(code) is GatewayContractErrorCode
        else GatewayContractErrorCode.INVALID_RESPONSE
    )
    return EntryNavigationView(
        NavigationScreen.ERROR,
        _ERROR_MESSAGES[safe_code],
        (_RETRY, _HELP),
        pending_deep_link=sanitize_deep_link(pending_deep_link),
        error_code=safe_code,
    )


def build_entry_view(
    response: GatewayEntryResponse, *, pending_deep_link: str | None = None
) -> EntryNavigationView:
    link = sanitize_deep_link(pending_deep_link)
    state, user = _unpack_entry_response(response)
    if state is GatewayRegistrationState.UNREGISTERED:
        return EntryNavigationView(
            NavigationScreen.REGISTRATION_REQUIRED,
            "Добро пожаловать! Для регистрации укажите имя, примите условия использования "
            "и подтвердите ознакомление с уведомлением о конфиденциальности. "
            "Телефон и электронная почта необязательны.",
            (_REGISTER, *_DOCUMENTS, _HELP),
            pending_deep_link=link,
        )
    if state is GatewayRegistrationState.REGISTERED_REQUIRES_LEGAL_RECORDS:
        return EntryNavigationView(
            NavigationScreen.LEGAL_UPDATE_REQUIRED,
            "Вы уже зарегистрированы. Чтобы продолжить, примите обновлённые условия "
            "использования и подтвердите ознакомление с актуальным уведомлением "
            "о конфиденциальности.",
            (_UPDATE, *_DOCUMENTS, _HELP),
            pending_deep_link=link,
        )
    if (
        state is not GatewayRegistrationState.REGISTERED_CURRENT
        or not is_valid_user_summary(user)
    ):
        return build_error_view(
            GatewayContractErrorCode.INVALID_RESPONSE, pending_deep_link=link
        )
    return _main_menu(user, link)


def _main_menu(user: GatewayUserSummary, link: str | None) -> EntryNavigationView:
    admin_options = tuple(
        option
        for permission, option in _ADMIN_OPTIONS.items()
        if permission in user.permissions
    )
    return EntryNavigationView(
        NavigationScreen.MAIN_MENU,
        "С возвращением! Выберите действие.",
        _MAIN_OPTIONS + admin_options,
        resume_deep_link=link,
        user=user,
    )

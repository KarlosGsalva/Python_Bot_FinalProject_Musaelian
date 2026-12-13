"""Russian entry navigation based on the latest identity response."""

import re
from dataclasses import dataclass
from enum import Enum, auto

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


def sanitize_deep_link(raw: str | None) -> str | None:
    if not isinstance(raw, str):
        return None
    token = raw.strip()
    return token if re.fullmatch(r"[A-Za-z0-9_-]{1,64}", token) else None


def build_error_view(
    code: GatewayContractErrorCode, *, pending_deep_link: str | None = None
) -> EntryNavigationView:
    return EntryNavigationView(
        NavigationScreen.ERROR,
        _ERROR_MESSAGES[code],
        (_RETRY, _HELP),
        pending_deep_link=sanitize_deep_link(pending_deep_link),
        error_code=code,
    )


def build_entry_view(
    response: GatewayEntryResponse, *, pending_deep_link: str | None = None
) -> EntryNavigationView:
    link = sanitize_deep_link(pending_deep_link)
    if response.state is GatewayRegistrationState.UNREGISTERED:
        return EntryNavigationView(
            NavigationScreen.REGISTRATION_REQUIRED,
            "Добро пожаловать! Для регистрации укажите имя, примите условия использования "
            "и подтвердите ознакомление с уведомлением о конфиденциальности. "
            "Телефон и электронная почта необязательны.",
            (_REGISTER, *_DOCUMENTS, _HELP),
            pending_deep_link=link,
        )
    if response.state is GatewayRegistrationState.REGISTERED_REQUIRES_LEGAL_RECORDS:
        return EntryNavigationView(
            NavigationScreen.LEGAL_UPDATE_REQUIRED,
            "Вы уже зарегистрированы. Чтобы продолжить, примите обновлённые условия "
            "использования и подтвердите ознакомление с актуальным уведомлением "
            "о конфиденциальности.",
            (_UPDATE, *_DOCUMENTS, _HELP),
            pending_deep_link=link,
        )
    if (
        response.state is not GatewayRegistrationState.REGISTERED_CURRENT
        or not isinstance(response.user, GatewayUserSummary)
    ):
        return build_error_view(
            GatewayContractErrorCode.INVALID_RESPONSE, pending_deep_link=link
        )
    return _main_menu(response.user, link)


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

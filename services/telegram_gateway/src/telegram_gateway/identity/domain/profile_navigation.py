"""Russian own-profile navigation driven by the latest Marketplace response."""

from dataclasses import dataclass
from enum import Enum, auto
from typing import Literal

from telegram_gateway.identity.contract import GatewayContractErrorCode as ErrorCode
from telegram_gateway.identity.contract import GatewayRegistrationState as State
from telegram_gateway.identity.domain.navigation import build_error_view
from telegram_gateway.identity.profile_contract import (
    GatewayDisclosureAction as Disclosure,
)
from telegram_gateway.identity.profile_contract import GatewayProfile

type ProfileField = Literal["display_name", "phone", "email"]


class ProfileScreen(Enum):
    PROFILE_OVERVIEW = auto()
    LEGAL_RENEWAL_REQUIRED = auto()
    FIELD_CORRECTION = auto()
    ERROR = auto()


class ProfileAction(Enum):
    EDIT_DISPLAY_NAME = "Изменить имя"
    SET_PHONE = "Указать телефон"
    CLEAR_PHONE = "Удалить телефон"
    SET_EMAIL = "Указать электронную почту"
    CLEAR_EMAIL = "Удалить электронную почту"
    GRANT_DIRECT_CONTACT_DISCLOSURE = "Разрешить показ контактов другим пользователям"
    WITHDRAW_DIRECT_CONTACT_DISCLOSURE = "Отозвать согласие на показ контактов"
    RENEW_LEGAL_RECORDS = "Принять условия и подтвердить ознакомление"
    WITHDRAW_LEGAL_RECORDS = "Отозвать принятие условий или подтверждение ознакомления"
    VIEW_TERMS = "Условия использования"
    VIEW_PRIVACY_NOTICE = "Уведомление о конфиденциальности"
    BACK_TO_PROFILE = "Вернуться в профиль"
    BACK_TO_MAIN_MENU = "В главное меню"
    RETRY_PROFILE = "Открыть профиль заново"


@dataclass(frozen=True, slots=True)
class ProfileOption:
    action: ProfileAction
    label: str


@dataclass(frozen=True, slots=True)
class ProfileView:
    screen: ProfileScreen
    message: str
    options: tuple[ProfileOption, ...]
    profile: GatewayProfile | None = None
    invalid_field: ProfileField | None = None
    error_code: ErrorCode | None = None
    can_continue_marketplace: bool = False


def _options(*actions: ProfileAction) -> tuple[ProfileOption, ...]:
    return tuple(ProfileOption(action, action.value) for action in actions)


def _overview(
    profile: GatewayProfile, version: str | None
) -> tuple[ProfileOption, ...]:
    actions = [ProfileAction.EDIT_DISPLAY_NAME, ProfileAction.SET_PHONE]
    if profile.phone:
        actions.append(ProfileAction.CLEAR_PHONE)
    actions.append(ProfileAction.SET_EMAIL)
    if profile.email:
        actions.append(ProfileAction.CLEAR_EMAIL)
    record = profile.direct_contact_disclosure
    active = record and (version is None or record.version == version)
    if active and record.action is Disclosure.GRANTED:
        actions.append(ProfileAction.WITHDRAW_DIRECT_CONTACT_DISCLOSURE)
    else:
        actions.append(ProfileAction.GRANT_DIRECT_CONTACT_DISCLOSURE)
    actions.append(ProfileAction.WITHDRAW_LEGAL_RECORDS)
    return _options(*actions, ProfileAction.BACK_TO_MAIN_MENU)


def build_profile_view(
    profile: GatewayProfile,
    *,
    notice: str | None = None,
    required_disclosure_version: str | None = None,
) -> ProfileView:
    state = profile.registration_state if isinstance(profile, GatewayProfile) else None
    current = state is State.REGISTERED_CURRENT
    if current:
        screen = ProfileScreen.PROFILE_OVERVIEW
        message = (
            "Мой профиль. Телефон и электронная почта необязательны. "
            "Для показа контактов другим пользователям нужно отдельное добровольное согласие."
        )
        menu = _overview(profile, required_disclosure_version)
    elif state is State.REGISTERED_REQUIRES_LEGAL_RECORDS:
        screen = ProfileScreen.LEGAL_RENEWAL_REQUIRED
        message = (
            "Чтобы продолжить, примите условия использования "
            "и подтвердите ознакомление с уведомлением о конфиденциальности."
        )
        documents = (ProfileAction.VIEW_TERMS, ProfileAction.VIEW_PRIVACY_NOTICE)
        menu = _options(*documents, ProfileAction.RENEW_LEGAL_RECORDS)
    else:
        return build_profile_error_view(ErrorCode.INVALID_RESPONSE)
    if notice:
        message = f"{notice}\n{message}"
    return ProfileView(screen, message, menu, profile, can_continue_marketplace=current)


def build_field_correction_view(field: ProfileField) -> ProfileView:
    hints = {
        "display_name": "Введите имя в одну строку, от 1 до 100 символов без управляющих знаков.",
        "phone": "Введите + и от 7 до 15 цифр с кодом страны. Первая цифра не может быть нулём.",
        "email": "Введите адрес почты без пробелов с одним знаком @ и доменом с точкой.",
    }
    back = _options(ProfileAction.BACK_TO_PROFILE)
    screen = ProfileScreen.FIELD_CORRECTION
    return ProfileView(screen, hints[field], back, invalid_field=field)


def build_profile_error_view(code: ErrorCode) -> ProfileView:
    messages = {
        ErrorCode.CONFLICT: "Данные изменились. Откройте профиль заново.",
        ErrorCode.VALIDATION_ERROR: "Проверьте введённые данные и повторите попытку.",
        ErrorCode.LEGAL_RECORDS_REQUIRED: "Откройте профиль и ознакомьтесь с актуальными документами.",
    }
    message = messages.get(code) or build_error_view(code).message
    retry = _options(ProfileAction.RETRY_PROFILE)
    return ProfileView(ProfileScreen.ERROR, message, retry, error_code=code)

"""Russian moderator administration navigation without supermoderator transfer."""

from dataclasses import dataclass
from enum import Enum, auto
from typing import Literal

from telegram_gateway.identity.contract import GatewayAdminPermission as Permission
from telegram_gateway.identity.contract import GatewayContractErrorCode as ErrorCode
from telegram_gateway.identity.domain.navigation import build_error_view
from telegram_gateway.identity.moderator_contract import (
    GatewayModeratorAccessResult,
    GatewayModeratorAction,
    GatewayModeratorChangeRequest,
)

type ModeratorInputField = Literal["target_user_id", "permissions", "reason"]

PERMISSION_LABELS = {
    Permission.MODERATE_LISTINGS: "Модерация объявлений",
    Permission.MODERATE_REVIEWS: "Модерация отзывов",
    Permission.RESOLVE_DISPUTES: "Рассмотрение споров",
    Permission.HANDLE_SAFETY_REPORTS: "Жалобы на нарушения безопасности",
    Permission.ACCESS_PRIVATE_BOT_FEEDBACK: "Частные отзывы о боте",
    Permission.PERFORM_DISPUTE_FALLBACK: "Резервное уведомление по спорам",
    Permission.MANAGE_MODERATORS: "Права модераторов",
}


class ModeratorAdminScreen(Enum):
    ADMIN_MENU = auto()
    CONFIRM_CHANGE = auto()
    RESULT = auto()
    INPUT_CORRECTION = auto()
    ERROR = auto()


class ModeratorAdminAction(Enum):
    START_GRANT = "Выдать права модератора"
    START_REVOKE = "Отозвать права модератора"
    CONFIRM_CHANGE = "Подтвердить изменение"
    CANCEL = "Отменить"
    BACK_TO_MAIN_MENU = "В главное меню"
    RETRY = "Повторить"


@dataclass(frozen=True, slots=True)
class ModeratorOption:
    action: ModeratorAdminAction
    label: str


@dataclass(frozen=True, slots=True)
class ModeratorAdminView:
    screen: ModeratorAdminScreen
    message: str
    options: tuple[ModeratorOption, ...]
    draft: GatewayModeratorChangeRequest | None = None
    result: GatewayModeratorAccessResult | None = None
    invalid_field: ModeratorInputField | None = None
    error_code: ErrorCode | None = None


def _options(*actions: ModeratorAdminAction) -> tuple[ModeratorOption, ...]:
    return tuple(ModeratorOption(action, action.value) for action in actions)


def _format_permissions(permissions: frozenset[Permission]) -> str:
    labels = sorted(PERMISSION_LABELS[p] for p in permissions)
    return ", ".join(labels) if labels else "нет прав"


def build_admin_menu_view() -> ModeratorAdminView:
    return ModeratorAdminView(
        ModeratorAdminScreen.ADMIN_MENU,
        "Управление правами обычных модераторов. Выберите действие.",
        _options(
            ModeratorAdminAction.START_GRANT,
            ModeratorAdminAction.START_REVOKE,
            ModeratorAdminAction.BACK_TO_MAIN_MENU,
        ),
    )


def build_confirmation_view(draft: GatewayModeratorChangeRequest) -> ModeratorAdminView:
    if not isinstance(draft, GatewayModeratorChangeRequest):
        return build_moderator_error_view(ErrorCode.VALIDATION_ERROR)
    verb = "выдать" if draft.action is GatewayModeratorAction.GRANT else "отозвать"
    labels = _format_permissions(draft.permissions)
    message = (
        f"Подтвердите действие: {verb} права ({labels}) "
        f"пользователю {draft.target_user_id}."
    )
    return ModeratorAdminView(
        ModeratorAdminScreen.CONFIRM_CHANGE,
        message,
        _options(ModeratorAdminAction.CONFIRM_CHANGE, ModeratorAdminAction.CANCEL),
        draft=draft,
    )


def build_result_view(result: GatewayModeratorAccessResult) -> ModeratorAdminView:
    if not isinstance(result, GatewayModeratorAccessResult):
        return build_moderator_error_view(ErrorCode.INVALID_RESPONSE)
    effective = _format_permissions(result.permissions)
    if result.changed:
        message = f"Права модератора обновлены. Текущие права: {effective}."
    else:
        message = f"Права модератора не изменились. Текущие права: {effective}."
    return ModeratorAdminView(
        ModeratorAdminScreen.RESULT,
        message,
        _options(
            ModeratorAdminAction.START_GRANT,
            ModeratorAdminAction.START_REVOKE,
            ModeratorAdminAction.BACK_TO_MAIN_MENU,
        ),
        result=result,
    )


def build_input_correction_view(field: ModeratorInputField) -> ModeratorAdminView:
    hints = {
        "target_user_id": "Введите корректный идентификатор пользователя в формате UUID.",
        "permissions": "Выберите хотя бы одно разрешённое право обычного модератора.",
        "reason": "Укажите причину в одну строку от 1 до 500 символов без управляющих знаков.",
    }
    return ModeratorAdminView(
        ModeratorAdminScreen.INPUT_CORRECTION,
        hints[field],
        _options(ModeratorAdminAction.CANCEL, ModeratorAdminAction.BACK_TO_MAIN_MENU),
        invalid_field=field,
    )


def build_moderator_error_view(code: ErrorCode) -> ModeratorAdminView:
    messages = {
        ErrorCode.UNREGISTERED: "Пользователь не найден или не завершил регистрацию.",
        ErrorCode.CONFLICT: "Права изменились одновременно. Повторите попытку.",
        ErrorCode.VALIDATION_ERROR: "Проверьте введённые параметры и повторите попытку.",
    }
    message = messages.get(code) or build_error_view(code).message
    return ModeratorAdminView(
        ModeratorAdminScreen.ERROR,
        message,
        _options(ModeratorAdminAction.RETRY, ModeratorAdminAction.BACK_TO_MAIN_MENU),
        error_code=code,
    )

"""Russian moderator administration prompts and closed callback tokens."""

from html import escape

from aiogram.types import Message

from telegram_gateway.bot import rendering as ui
from telegram_gateway.identity.contract import GatewayAdminPermission as Permission
from telegram_gateway.identity.domain.moderator_navigation import (
    PERMISSION_LABELS,
    ModeratorAdminAction,
    ModeratorAdminView,
)

_TOKENS = {
    ModeratorAdminAction.START_GRANT: "mod:start_grant",
    ModeratorAdminAction.START_REVOKE: "mod:start_revoke",
    ModeratorAdminAction.CONFIRM_CHANGE: "mod:confirm",
    ModeratorAdminAction.CANCEL: "mod:cancel",
    ModeratorAdminAction.BACK_TO_MAIN_MENU: "mod:back_main",
    ModeratorAdminAction.RETRY: "mod:retry",
}
ACTIONS = {token: action for action, token in _TOKENS.items()}
PERMISSION_TOKENS = {
    "mod:perm:listings": Permission.MODERATE_LISTINGS,
    "mod:perm:reviews": Permission.MODERATE_REVIEWS,
    "mod:perm:disputes": Permission.RESOLVE_DISPUTES,
    "mod:perm:safety": Permission.HANDLE_SAFETY_REPORTS,
    "mod:perm:feedback": Permission.ACCESS_PRIVATE_BOT_FEEDBACK,
}
PERMISSIONS_DONE = "mod:perms_done"
_CANCEL = (ModeratorAdminAction.CANCEL.value, _TOKENS[ModeratorAdminAction.CANCEL])


async def show_moderator_view(message: Message, view: ModeratorAdminView) -> None:
    buttons = [(option.label, _TOKENS[option.action]) for option in view.options]
    await ui.reply(message, escape(view.message, quote=True), *buttons)


async def ask_target(message: Message) -> None:
    await ui.reply(
        message, "Введите идентификатор пользователя в формате UUID.", _CANCEL
    )


async def ask_permissions(message: Message, selected: frozenset[Permission]) -> None:
    buttons = [
        (
            f"{'☑' if permission in selected else '☐'} {PERMISSION_LABELS[permission]}",
            token,
        )
        for token, permission in PERMISSION_TOKENS.items()
    ]
    await ui.reply(
        message,
        "Выберите права обычного модератора.",
        *buttons,
        ("Продолжить", PERMISSIONS_DONE),
        _CANCEL,
    )


async def ask_reason(message: Message) -> None:
    await ui.reply(
        message, "Укажите причину в одну строку (от 1 до 500 символов).", _CANCEL
    )

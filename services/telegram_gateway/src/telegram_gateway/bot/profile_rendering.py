"""Private profile summaries and controls for Telegram HTML messages."""

from enum import Enum
from html import escape

from aiogram.types import Message

from telegram_gateway.bot import rendering as ui
from telegram_gateway.identity.domain.profile_navigation import ProfileAction as Action
from telegram_gateway.identity.domain.profile_navigation import ProfileView
from telegram_gateway.identity.profile_contract import (
    GatewayDirectContactDisclosure,
    GatewayDisclosureAction,
)


class Withdrawal(Enum):
    TERMS = "prof:withdraw_terms"
    PRIVACY = "prof:withdraw_privacy"


_TOKENS = {
    Action.EDIT_DISPLAY_NAME: "prof:edit_name",
    Action.SET_PHONE: "prof:set_phone",
    Action.CLEAR_PHONE: "prof:clear_phone",
    Action.SET_EMAIL: "prof:set_email",
    Action.CLEAR_EMAIL: "prof:clear_email",
    Action.GRANT_DIRECT_CONTACT_DISCLOSURE: "prof:grant_disclosure",
    Action.WITHDRAW_DIRECT_CONTACT_DISCLOSURE: "prof:withdraw_disclosure",
    Action.RENEW_LEGAL_RECORDS: "prof:renew_legal",
    Action.WITHDRAW_LEGAL_RECORDS: "prof:withdraw_legal",
    Action.VIEW_TERMS: "prof:view_terms",
    Action.VIEW_PRIVACY_NOTICE: "prof:view_privacy",
    Action.BACK_TO_PROFILE: "prof:back_profile",
    Action.BACK_TO_MAIN_MENU: "prof:back_main",
    Action.RETRY_PROFILE: "prof:retry",
}
ACTIONS: dict[str, Action | Withdrawal] = {
    **{token: action for action, token in _TOKENS.items()},
    **{choice.value: choice for choice in Withdrawal},
}
BACK = (Action.BACK_TO_PROFILE.value, _TOKENS[Action.BACK_TO_PROFILE])
PROMPTS = {
    Action.EDIT_DISPLAY_NAME: "Введите новое имя в одну строку (от 1 до 100 символов).",
    Action.SET_PHONE: "Введите телефон в международном формате с + и кодом страны.",
    Action.SET_EMAIL: "Введите адрес электронной почты.",
}


def _disclosure(
    record: GatewayDirectContactDisclosure | None, view: ProfileView
) -> str:
    if record is None:
        return "согласие не дано"
    version = escape(record.version)
    if record.action is GatewayDisclosureAction.WITHDRAWN:
        return f"согласие отозвано (версия {version})"
    actions = {option.action for option in view.options}
    if Action.GRANT_DIRECT_CONTACT_DISCLOSURE in actions:
        return f"требуется новое согласие (прежняя версия {version})"
    return f"согласие дано для версии {version}"


def _summary(view: ProfileView) -> str:
    profile = view.profile
    if profile is None:
        return ""
    username = profile.telegram_username
    terms = profile.accepted_terms_version
    privacy = profile.acknowledged_privacy_notice_version
    acceptance = f"приняты ({escape(terms)})" if terms else "не приняты"
    notice = (
        f"ознакомление подтверждено ({escape(privacy)})"
        if privacy
        else "ознакомление не подтверждено"
    )
    disclosure = _disclosure(profile.direct_contact_disclosure, view)
    return (
        f"Имя: <code>{escape(profile.display_name)}</code>\n"
        f"Telegram: {escape('@' + username) if username else 'не указан'}\n"
        f"Телефон: {escape(profile.phone or 'не указан')}\n"
        f"Почта: {escape(profile.email or 'не указана')}\n\n"
        f"Условия использования: {acceptance}\n"
        f"Уведомление о конфиденциальности: {notice}\n"
        f"Показ контактов другим пользователям: {disclosure}"
    )


async def show_profile_view(message: Message, view: ProfileView) -> None:
    text = escape(view.message)
    if summary := _summary(view):
        text += "\n\n" + summary
    buttons = [(option.label, _TOKENS[option.action]) for option in view.options]
    await ui.reply(message, text, *buttons)


async def ask_withdrawal(message: Message) -> None:
    await ui.reply(
        message,
        "Что вы хотите отозвать? Для возврата в основное меню потребуется обновить подтверждения.",
        ("Отозвать принятие условий использования", Withdrawal.TERMS.value),
        (
            "Отозвать подтверждение ознакомления с уведомлением о конфиденциальности",
            Withdrawal.PRIVACY.value,
        ),
        BACK,
    )

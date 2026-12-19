"""Administrative listing screens and callback protocol."""

import re
from html import escape
from uuid import UUID

from aiogram.types import Message

from telegram_gateway.bot import rendering as ui
from telegram_gateway.bot.owner_listings_rendering import resolve_view_listing_id
from telegram_gateway.identity.contract import GatewayContractErrorCode as Code
from telegram_gateway.listings.domain.lifecycle_navigation import LifecycleView, Screen
from telegram_gateway.listings.lifecycle_labels import ERROR_MESSAGES
from telegram_gateway.listings.lifecycle_labels import LifecycleAction as Action
from telegram_gateway.listings.moderation_responses import (
    GatewayListingStatus as Status,
)

ADMIN_ACTIONS = {
    "unpublish": Action.ADMIN_UNPUBLISH,
    "restrict": Action.RESTRICT,
    "unrestrict": Action.UNRESTRICT,
}


def action_buttons(view: LifecycleView, key: str) -> list[tuple[str, str]]:
    return [
        (action.value, f"alst:act:{op}:{key}")
        for op, action in ADMIN_ACTIONS.items()
        if action in view.options
    ]


def parse_callback(raw: str) -> list[str] | None:
    if len(raw.encode("utf-8", errors="surrogatepass")) > 64:
        return None

    pattern = (
        r"alst:(?:lookup|menu|open:[0-9a-f]{32}|can:[0-9a-f]{16}"
        r"|act:(?:unpublish|restrict|unrestrict):[0-9a-f]{32}"
        r"|cfm:(?:ok|no):[0-9a-f]{16})"
    )
    if re.fullmatch(pattern, raw) is None:
        return None

    return raw.split(":")[1:]


UUID_HINT = "Введите идентификатор объявления в формате UUID."
_SAFETY_HINT = (
    "Раздел жалоб на нарушения безопасности пока не подключён. "
    "Сейчас здесь доступно управление объявлением по идентификатору."
)


async def ask_listing_id(
    message: Message, token: str, *, safety_entry: bool = False
) -> None:
    text = f"{_SAFETY_HINT}\n{UUID_HINT}" if safety_entry else UUID_HINT
    await ui.reply(message, text, ("Отмена", f"alst:can:{token}"))


async def show_detail(message: Message, view: LifecycleView, own: bool) -> None:
    listing = view.listing_state
    if view.screen is not Screen.ADMIN_ACTIONS or listing is None:
        await show_read_error(message, view.error_code or Code.INVALID_RESPONSE)
        return

    approved = listing.approved_content_version
    approved_text = str(approved) if approved is not None else "—"
    owner_suffix = " (ваше объявление)" if own else ""
    text = (
        f"Объявление: <code>{listing.listing_id}</code>\n"
        f"Владелец: <code>{listing.owner_user_id}</code>{owner_suffix}\n"
        f"Версия: {listing.content_version}\n"
        f"Одобренная версия: {approved_text}\n\n"
        f"{escape(view.message)}"
    )
    key = listing.listing_id.hex
    buttons = action_buttons(view, key)
    if own and listing.status is Status.APPROVED and listing.is_active:
        buttons.append(("Открыть как владелец", f"olst:open:{key}"))
    await ui.reply(
        message,
        text,
        *buttons,
        ("Обновить", f"alst:open:{key}"),
        ("Другое объявление", "alst:lookup"),
        ("В главное меню", "alst:menu"),
    )


async def show_read_error(message: Message, code: Code) -> None:
    text = (
        "Не удалось загрузить состояние объявления. Попробуйте позже."
        if code in (Code.UNAVAILABLE, Code.INVALID_RESPONSE)
        else ERROR_MESSAGES[code]
    )
    await ui.reply(
        message,
        escape(text),
        ("Другое объявление", "alst:lookup"),
        ("В главное меню", "alst:menu"),
    )


async def show_expired(message: Message) -> None:
    await ui.reply(
        message,
        "Сеанс истёк. Откройте объявление заново.",
        ("Другое объявление", "alst:lookup"),
        ("В главное меню", "alst:menu"),
    )


async def show_action_result(message: Message, view: LifecycleView) -> None:
    buttons = []
    listing_id = resolve_view_listing_id(view)
    if Action.BACK_TO_LISTING in view.options and listing_id:
        buttons.append(("К объявлению", f"alst:open:{listing_id.hex}"))
    if Action.BACK_TO_LISTINGS in view.options:
        buttons.append(("Другое объявление", "alst:lookup"))
    if Action.BACK_TO_MAIN_MENU in view.options:
        buttons.append(("В главное меню", "alst:menu"))
    await ui.reply(message, escape(view.message), *buttons)


async def show_confirmation(
    message: Message, listing_id: UUID, view: LifecycleView, token: str
) -> None:
    await ui.reply(
        message,
        f"Объявление: <code>{listing_id}</code>\n{escape(view.message)}",
        ("Подтвердить", f"alst:cfm:ok:{token}"),
        ("Отмена", f"alst:cfm:no:{token}"),
    )

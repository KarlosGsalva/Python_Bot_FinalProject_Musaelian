"""Administrative listing screens and callback protocol."""

import re
from html import escape

from aiogram.types import Message

from telegram_gateway.bot import rendering as ui
from telegram_gateway.identity.contract import GatewayContractErrorCode as Code
from telegram_gateway.listings.domain.lifecycle_navigation import LifecycleView, Screen
from telegram_gateway.listings.lifecycle_labels import ERROR_MESSAGES
from telegram_gateway.listings.moderation_responses import (
    GatewayListingStatus as Status,
)


def parse_callback(raw: str) -> list[str] | None:
    if len(raw.encode("utf-8", errors="surrogatepass")) > 64:
        return None

    pattern = r"alst:(?:lookup|menu|open:[0-9a-f]{32}|can:[0-9a-f]{16})"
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
    buttons = []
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

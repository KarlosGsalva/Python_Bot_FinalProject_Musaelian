"""Owner listing screens and the compact Telegram callback protocol."""

import re
from html import escape
from uuid import UUID

from aiogram.types import Message

from telegram_gateway.bot import rendering as ui
from telegram_gateway.bot.draft_rendering import Button, format_listing_detail
from telegram_gateway.identity.contract import GatewayContractErrorCode as Code
from telegram_gateway.listings.domain.lifecycle_navigation import Action, LifecycleView
from telegram_gateway.listings.lifecycle_contract import GatewayEditableListing
from telegram_gateway.listings.lifecycle_labels import ERROR_MESSAGES, STATUS_LABELS
from telegram_gateway.listings.moderation_responses import (
    GatewayListingStatus as Status,
)
from telegram_gateway.listings.read_contract import (
    OWNER_LISTINGS_MAX_OFFSET,
    GatewayOwnerListingPage,
)

PAGE_SIZE = 5
FILTERS = {
    "all": (None, "Все"),
    "draft": (Status.DRAFT, "Черновики"),
    "pending": (Status.PENDING_MODERATION, STATUS_LABELS[Status.PENDING_MODERATION]),
    "approved": (Status.APPROVED, STATUS_LABELS[Status.APPROVED]),
    "rejected": (Status.REJECTED, STATUS_LABELS[Status.REJECTED]),
}
OWNER_ACTIONS = {
    "withdraw": Action.WITHDRAW,
    "unpublish": Action.OWNER_UNPUBLISH,
    "republish": Action.REPUBLISH,
}
_TOKEN = r"[0-9a-f]{16}"
_ID = r"[0-9a-f]{32}"
_CALLBACK = re.compile(
    rf"olst:(?:list:(?:{'|'.join(FILTERS)}):(?:0|[1-9][0-9]{{0,18}})"
    rf"|open:{_ID}|act:(?:{'|'.join(OWNER_ACTIONS)}|submit):{_ID}"
    rf"|cfm:(?:ok|no):{_TOKEN}|menu)"
)
BACK_LIST = (Action.BACK_TO_LISTINGS.value, "olst:list:all:0")
MAIN_MENU = (Action.BACK_TO_MAIN_MENU.value, "olst:menu")
_READ_ERRORS = ERROR_MESSAGES | {
    Code.UNAVAILABLE: "Не удалось загрузить объявления. Попробуйте позже.",
    Code.INVALID_RESPONSE: "Не удалось загрузить объявления. Попробуйте позже.",
}


def parse_callback(raw: str) -> list[str] | None:
    if len(raw.encode("utf-8", errors="surrogatepass")) > 64 or not _CALLBACK.fullmatch(
        raw
    ):
        return None
    parts = raw.split(":")[1:]
    if parts[0] == "list" and int(parts[-1]) > OWNER_LISTINGS_MAX_OFFSET:
        return None
    return parts


def valid_token(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch(_TOKEN, value) is not None


def can_submit(listing: GatewayEditableListing) -> bool:
    return (
        listing.status in (Status.DRAFT, Status.REJECTED)
        and listing.is_ready_for_submission
    )


def back_to_listing(listing_id: UUID) -> Button:
    return Action.BACK_TO_LISTING.value, f"olst:open:{listing_id.hex}"


def resolve_view_listing_id(view: LifecycleView) -> UUID | None:
    if view.selected_listing_id is not None:
        return view.selected_listing_id
    for result in (view.edit_result, view.withdrawal_result, view.availability_result):
        if result is not None:
            return result.listing.listing_id
    listing = view.editable_listing or view.listing_state
    return listing.listing_id if listing is not None else None


def _list_token(key: str, offset: int) -> str:
    return f"olst:list:{key}:{offset}"


def _button_label(label: str) -> str:
    encoded = label.encode("utf-16-le")
    if len(encoded) <= 128:
        return label
    return encoded[:126].decode("utf-16-le", errors="ignore").rstrip() + "…"


def _page_buttons(page: GatewayOwnerListingPage, key: str) -> list[Button]:
    offset = page.offset
    buttons = [
        (label, _list_token(filter_key, 0))
        for filter_key, (_, label) in FILTERS.items()
    ]
    if offset > 0:
        buttons.append(("Назад", _list_token(key, max(0, offset - PAGE_SIZE))))
    if page.has_more and offset <= OWNER_LISTINGS_MAX_OFFSET - PAGE_SIZE:
        buttons.append(("Вперёд", _list_token(key, offset + PAGE_SIZE)))
    return [
        *buttons,
        ("Обновить", _list_token(key, offset)),
        ("Создать объявление", "drf:act:create_draft"),
        MAIN_MENU,
    ]


async def show_owner_list(
    message: Message, page: GatewayOwnerListingPage, key: str
) -> None:
    text = f"<b>Мои объявления</b>\n{escape(FILTERS[key][1])} · Страница {page.offset // PAGE_SIZE + 1}"
    if not page.listings:
        empty = (
            "У вас пока нет объявлений."
            if key == "all"
            else "Нет объявлений с таким статусом."
        )
        text += f"\n\n{empty}"
    buttons = [
        (
            _button_label(f"[{STATUS_LABELS[listing.status]}] {listing.title}"),
            back_to_listing(listing.listing_id)[1],
        )
        for listing in page.listings
    ]
    await ui.reply(message, text, *buttons, *_page_buttons(page, key))


async def show_owner_detail(message: Message, view: LifecycleView) -> None:
    listing = view.editable_listing
    if listing is None:
        await show_read_error(message, Code.INVALID_RESPONSE)
        return
    key = listing.listing_id.hex
    buttons = []
    if listing.status is Status.DRAFT:
        buttons.append((Action.EDIT.value, f"drf:open:{key}"))
    if can_submit(listing):
        buttons.append(("Отправить на модерацию", f"olst:act:submit:{key}"))
    buttons.extend(
        (action.value, f"olst:act:{operation}:{key}")
        for operation, action in OWNER_ACTIONS.items()
        if action in view.options
    )
    text = f"{format_listing_detail(listing)}\n\n{escape(view.message)}"
    await ui.reply(message, text, *buttons, BACK_LIST, MAIN_MENU)


async def show_lifecycle_result(message: Message, view: LifecycleView) -> None:
    buttons = {
        Action.BACK_TO_LISTINGS: BACK_LIST,
        Action.BACK_TO_MAIN_MENU: MAIN_MENU,
    }
    if key := resolve_view_listing_id(view):
        buttons[Action.BACK_TO_LISTING] = back_to_listing(key)
    await ui.reply(
        message,
        escape(view.message),
        *(buttons[action] for action in view.options if action in buttons),
    )


async def show_read_error(message: Message, code: Code) -> None:
    await ui.reply(message, escape(_READ_ERRORS[code]), BACK_LIST, MAIN_MENU)

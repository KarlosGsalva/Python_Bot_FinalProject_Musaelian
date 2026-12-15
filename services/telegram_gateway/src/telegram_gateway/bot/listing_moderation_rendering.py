"""Private moderation pages and delivery of submitted listing content."""

from collections.abc import Iterator
from dataclasses import dataclass
from html import escape
from uuid import UUID

from aiogram.exceptions import TelegramBadRequest
from aiogram.types import Message

from telegram_gateway.bot import rendering as ui
from telegram_gateway.listings.domain.moderation_navigation import (
    ModerationAction as Action,
)
from telegram_gateway.listings.domain.moderation_navigation import (
    ModerationScreen as Screen,
)
from telegram_gateway.listings.domain.moderation_navigation import ModerationView
from telegram_gateway.listings.moderation_contract import GatewayModerationQueueEntry

type Button = tuple[str, str]
ENTRY_TOKEN = "nav:admin_moderate_listings"
CALLBACK_PREFIX = "lmod:"
PAGE_PREFIX = f"{CALLBACK_PREFIX}page:"
OPEN_PREFIX = f"{CALLBACK_PREFIX}open:"
ACTION_TOKENS = {
    Action.REFRESH_QUEUE: f"{CALLBACK_PREFIX}act:refresh",
    Action.BACK_TO_QUEUE: f"{CALLBACK_PREFIX}act:queue",
    Action.BACK_TO_MAIN_MENU: f"{CALLBACK_PREFIX}act:main",
    Action.RETRY: f"{CALLBACK_PREFIX}act:retry",
}
QUEUE_PAGE_SIZE = 5
_BUTTON_TITLE_LIMIT = 48
_MESSAGE_LIMIT = 4096


@dataclass(frozen=True, slots=True)
class InspectionDelivery:
    total_photos: int
    failed_photos: int

    @property
    def is_complete(self) -> bool:
        return self.failed_photos == 0


def _navigation(view: ModerationView) -> list[Button]:
    return [
        (action.value, ACTION_TOKENS[action])
        for action in view.options
        if action in ACTION_TOKENS
    ]


def _entry_button(entry: GatewayModerationQueueEntry) -> Button:
    title = entry.submission.content.title
    if len(title) > _BUTTON_TITLE_LIMIT:
        title = title[:_BUTTON_TITLE_LIMIT] + "…"
    if entry.listing_is_restricted:
        title += " (ограничено)"
    return title, f"{OPEN_PREFIX}{entry.submission.submission_id.hex}"


async def show_queue(message: Message, view: ModerationView, page: int) -> None:
    total = len(view.entries)
    if not total:
        await show_notice(message, view)
        return
    pages = (total + QUEUE_PAGE_SIZE - 1) // QUEUE_PAGE_SIZE
    page = min(page, pages)
    offset = (page - 1) * QUEUE_PAGE_SIZE
    buttons = [
        _entry_button(entry)
        for entry in view.entries[offset : offset + QUEUE_PAGE_SIZE]
    ]
    if page > 1:
        buttons.append(("Назад", f"{PAGE_PREFIX}{page - 1}"))
    if page < pages:
        buttons.append(("Далее", f"{PAGE_PREFIX}{page + 1}"))
    header = (
        f"Очередь модерации объявлений (страница {page} из {pages}, всего {total})."
    )
    await ui.reply(message, header, *buttons, *_navigation(view))


async def show_notice(message: Message, view: ModerationView) -> None:
    await ui.reply(message, escape(view.message, quote=True), *_navigation(view))


def _field_chunks(heading: str, text: str) -> Iterator[str]:
    prefix = f"<b>{heading}</b>\n"
    parts = [prefix]
    units = len(prefix)
    for character in text:
        escaped = escape(character, quote=True)
        width = 2 if ord(character) > 0xFFFF else len(escaped)
        if units + width > _MESSAGE_LIMIT:
            yield "".join(parts)
            parts = []
            units = 0
        parts.append(escaped)
        units += width
    yield "".join(parts)


async def _deliver_photos(
    message: Message, photos: tuple[str, ...]
) -> InspectionDelivery:
    total = len(photos)
    failed = 0
    for index, file_id in enumerate(photos, start=1):
        try:
            await message.answer_photo(photo=file_id, caption=f"Фото {index}/{total}")
        except TelegramBadRequest:
            failed += 1
    return InspectionDelivery(total, failed)


def _delivery_summary(delivery: InspectionDelivery) -> str:
    if not delivery.is_complete:
        return (
            "Осмотр неполный: не удалось отобразить "
            f"{delivery.failed_photos} из {delivery.total_photos} фотографий."
        )
    if delivery.total_photos == 0:
        return "Фотографии отсутствуют."
    return "Материалы заявки показаны полностью."


def _inspection_buttons(
    view: ModerationView, submission_id: UUID, decisions_enabled: bool
) -> list[Button]:
    buttons = _navigation(view)
    if decisions_enabled:
        buttons[:0] = [
            (
                action.value,
                f"{CALLBACK_PREFIX}{action.name.lower()}:{submission_id.hex}",
            )
            for action in view.options
            if action in (Action.APPROVE, Action.REJECT)
        ]
    return buttons


async def show_inspection(
    message: Message, view: ModerationView, *, decisions_enabled: bool = False
) -> InspectionDelivery:
    if view.entry is None:
        raise ValueError("Submission inspection requires an entry")
    submission = view.entry.submission
    content = submission.content
    location = (
        "Точные координаты скрыты."
        if content.location.has_coordinates
        else "Точные координаты не указаны."
    )
    await ui.reply(
        message,
        f"{escape(view.message, quote=True)}\nФотографий: {len(content.photos)}.\n{location}",
    )
    for heading, text in (
        ("Описание", content.description),
        ("Условия аренды", content.rental_terms),
    ):
        for chunk in _field_chunks(heading, text):
            await ui.reply(message, chunk)
    delivery = await _deliver_photos(message, content.photos)
    buttons = _inspection_buttons(
        view, submission.submission_id, decisions_enabled and delivery.is_complete
    )
    await ui.reply(message, _delivery_summary(delivery), *buttons)
    return delivery


async def show_read_view(message: Message, view: ModerationView, page: int = 1) -> None:
    if view.screen is Screen.QUEUE:
        await show_queue(message, view, page)
    elif view.screen is Screen.SUBMISSION_DETAIL:
        await show_inspection(message, view)
    else:
        await show_notice(message, view)

"""Deliver private submission content for inspection."""

from collections.abc import Iterator
from dataclasses import dataclass
from html import escape

from aiogram.exceptions import TelegramBadRequest
from aiogram.types import Message

from telegram_gateway.bot import rendering as ui
from telegram_gateway.listings.domain.moderation_navigation import ModerationView

_MESSAGE_LIMIT = 4096


@dataclass(frozen=True, slots=True)
class InspectionDelivery:
    total_photos: int
    failed_photos: int

    @property
    def is_complete(self) -> bool:
        return self.failed_photos == 0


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


async def show_inspection(message: Message, view: ModerationView) -> InspectionDelivery:
    if view.entry is None:
        raise ValueError("Submission inspection requires an entry")
    content = view.entry.submission.content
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
    return await _deliver_photos(message, content.photos)

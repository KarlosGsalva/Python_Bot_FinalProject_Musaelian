"""Russian owner edit prompts and token-bound callback grammar."""

import re
from html import escape

from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State
from aiogram.types import Message

from telegram_gateway.bot import rendering as ui
from telegram_gateway.bot.draft_rendering import Button, format_listing_detail
from telegram_gateway.bot.owner_edit_context import FIELDS, EditSession, Steps
from telegram_gateway.bot.owner_listings_rendering import BACK_LIST, back_to_listing
from telegram_gateway.listings import draft_labels as labels
from telegram_gateway.listings.draft_contract import City
from telegram_gateway.listings.lifecycle_contract import GatewayEditableListing
from telegram_gateway.listings.moderation_responses import GatewayListingStatus

_TOKEN = "[0-9a-f]{16}"
_ID = "[0-9a-f]{32}"
_OPTIONAL = ("desc", "terms", "cat", "price", "loc", "photos")
_PICKERS = {
    Steps.selecting_category: ("cat", labels.CATEGORY_LABELS),
    Steps.selecting_currency: ("cur", labels.CURRENCY_LABELS),
    Steps.selecting_period: ("per", labels.PERIOD_UNIT_LABELS),
    Steps.selecting_mode: ("mode", labels.CONTACT_MODE_LABELS),
}
_CHOICES = "|".join(
    f"{kind}:{_TOKEN}:(?:{'|'.join(item.value for item in picker)})"
    for kind, picker in _PICKERS.values()
)
_CALLBACK = re.compile(
    rf"olst:(?:edit:{_ID}|ef:(?:{'|'.join(FIELDS)}):{_TOKEN}"
    rf"|clr:(?:{'|'.join(_OPTIONAL)}):{_TOKEN}"
    rf"|ec:(?:{_CHOICES}|(?:all|cityonly):{_TOKEN}|c:{_TOKEN}:{_ID}"
    rf"|flag:{_TOKEN}:(?:0|1|2|save)|photos:{_TOKEN}:save))"
)
_PROMPTS = {
    Steps.selecting_category: "Выберите категорию.",
    Steps.selecting_currency: "Выберите валюту.",
    Steps.selecting_period: "Выберите период аренды.",
    Steps.selecting_mode: "Выберите способ связи.",
    Steps.waiting_text: "Введите новое значение.",
    Steps.waiting_price_amount: "Введите сумму аренды.",
    Steps.waiting_city_query: "Введите название города.",
    Steps.waiting_location_coords: "При желании прикрепите геопозицию через меню вложений Telegram.",
    Steps.selecting_flags: "Выберите способы прямой связи.",
}
CALLBACK_STEPS = {
    **{kind: step for step, (kind, _) in _PICKERS.items()},
    "all": Steps.waiting_city_query,
    "c": Steps.selecting_city,
    "cityonly": Steps.waiting_location_coords,
    "flag": Steps.selecting_flags,
    "photos": Steps.waiting_photos,
}


def parse_edit_callback(raw: str) -> list[str] | None:
    if len(raw.encode("utf-8", errors="surrogatepass")) > 64:
        return None
    return raw.split(":")[1:] if _CALLBACK.fullmatch(raw) else None


async def show_edit_menu(
    message: Message, listing: GatewayEditableListing, token: str
) -> None:
    text = f"{format_listing_detail(listing)}\n\nВыберите поле для редактирования."
    if listing.status is GatewayListingStatus.APPROVED:
        text += (
            "\n\nФактические изменения названия, описания, условий аренды, категории, цены, "
            "местоположения или фотографий отменяют одобрение и возвращают объявление в "
            "непубличный черновик. Нужна повторная модерация. Неизменённые значения и изменение "
            "только настроек связи сохраняют одобрение."
        )
    buttons = []
    for key, (field, _) in FIELDS.items():
        name = field.upper()
        buttons.append(
            (labels.DraftAction[f"EDIT_{name}"].value, f"olst:ef:{key}:{token}")
        )
        if key in _OPTIONAL and getattr(listing, field):
            label = labels.DraftAction[f"CLEAR_{name}"].value
            buttons.append((label, f"olst:clr:{key}:{token}"))
    await ui.reply(
        message, text, *buttons, back_to_listing(listing.listing_id), BACK_LIST
    )


def _step_buttons(step: State, token: str, flags: int, count: int) -> list[Button]:
    if picker := _PICKERS.get(step):
        kind, choices = picker
        prefix = f"olst:ec:{kind}:{token}"
        return [(label, f"{prefix}:{item.value}") for item, label in choices.items()]
    if step == Steps.waiting_city_query:
        return [("Показать все города", f"olst:ec:all:{token}")]
    if step == Steps.waiting_location_coords:
        return [("Сохранить только город (без координат)", f"olst:ec:cityonly:{token}")]
    if step == Steps.selecting_flags:
        prefix = f"olst:ec:flag:{token}"
        labels = ("Telegram", "Телефон", "Электронная почта")
        buttons = [
            (f"{'☑' if flags & (1 << i) else '☐'} {label}", f"{prefix}:{i}")
            for i, label in enumerate(labels)
        ]
        if flags:
            buttons.append(("Сохранить", f"{prefix}:save"))
        return buttons
    if step == Steps.waiting_photos and count:
        return [("Сохранить фотографии", f"olst:ec:photos:{token}:save")]
    return []


async def show_edit_prompt(
    message: Message,
    session: EditSession,
    hint: str = "",
    *,
    cities: tuple[City, ...] = (),
) -> None:
    step, data = session.step, session.data
    token = data["token"]
    count = len(data["photos"]) if step == Steps.waiting_photos else 0
    if cities:
        text = escape(hint)
        buttons = [
            (city.label, f"olst:ec:c:{token}:{city.city_id.hex}")
            for city in cities[:20]
        ]
        if len(cities) > 20:
            text += "\nУточните запрос, чтобы увидеть нужный город."
    else:
        text = _PROMPTS.get(
            step, f"Отправьте до 10 новых фотографий. Выбрано: {count}."
        )
        if hint:
            text = f"{escape(hint)}\n{text}"
        buttons = _step_buttons(step, token, data.get("flags", 0), count)
    await ui.reply(message, text, *buttons, back_to_listing(session.listing_id))


async def expire(message: Message, state: FSMContext) -> None:
    await state.clear()
    text = "Сеанс редактирования истёк. Откройте список объявлений заново."
    await ui.reply(message, text, BACK_LIST)

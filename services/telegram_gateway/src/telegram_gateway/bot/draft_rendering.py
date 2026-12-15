"""Russian HTML replies and compact callbacks for private drafts."""

from html import escape
from uuid import UUID

from aiogram.types import Message

from telegram_gateway.bot import rendering as ui
from telegram_gateway.listings import draft_contract as dto
from telegram_gateway.listings import draft_labels as labels
from telegram_gateway.listings.domain import draft_navigation as nav
from telegram_gateway.listings.lifecycle_contract import GatewayEditableListing

type Button = tuple[str, str]
Action = nav.DraftAction
Screen = nav.DraftScreen
_ACTIONS = {
    action.name.lower().removesuffix("_preferences"): action for action in Action
}
_ACTIONS["submit"] = _ACTIONS.pop("submit_for_moderation")
_TOKENS = {action: f"drf:act:{token}" for token, action in _ACTIONS.items()}
_CITY_LIMIT = 20
_MENU = {Action.CREATE_DRAFT, Action.BACK_TO_DRAFTS, Action.BACK_TO_MAIN_MENU}
ALL_CITIES = ("Показать все города", "drf:catalog:all")
CITY_ONLY = ("Сохранить только город (без координат)", "drf:location:city")
_SHARING = ("Telegram", "Телефон", "Электронная почта")
_PICKERS = {
    "category": labels.CATEGORY_LABELS,
    "currency": labels.CURRENCY_LABELS,
    "period": labels.PERIOD_UNIT_LABELS,
    "mode": labels.CONTACT_MODE_LABELS,
}


def action_button(action: Action, listing_id: UUID | None = None) -> Button:
    token = _TOKENS[action]
    if action in _MENU:
        listing_id = None
    return action.value, f"{token}:{listing_id.hex}" if listing_id else token


def read_id(value: object) -> UUID | None:
    if isinstance(value, str) and len(value) == 32:
        try:
            key = UUID(value)
        except ValueError:
            return None
        return key if key.hex == value else None
    return None


def navigation(kind: str, value: str) -> tuple[Action, UUID | None] | None:
    if kind == "open":
        key = read_id(value)
        return (Action.BACK_TO_DRAFT, key) if key else None
    action_name, separator, identifier = value.partition(":")
    action, key = _ACTIONS.get(action_name), read_id(identifier)
    if action is None or (separator and key is None):
        return None
    if action in _MENU:
        return (action, None) if not separator else None
    if key is not None or action is Action.RETRY:
        return action, key
    return None


def picker(kind: str) -> tuple[Button, ...]:
    return tuple(
        (label, f"drf:{kind}:{value.value}") for value, label in _PICKERS[kind].items()
    )


def accepts_choice(kind: str, value: str) -> bool:
    if kind == "city":
        return read_id(value) is not None
    if kind in _PICKERS:
        return any(item.value == value for item in _PICKERS[kind])
    return value in {
        "flag": ("0", "1", "2", "save"),
        "photos": ("save",),
        "location": ("city",),
        "catalog": ("all",),
    }.get(kind, ())


async def prompt(
    message: Message, text: str, *buttons: Button, listing_id: UUID | None = None
) -> None:
    back = Action.BACK_TO_DRAFT if listing_id else Action.BACK_TO_DRAFTS
    await ui.reply(message, text, *buttons, action_button(back, listing_id))


async def contact_flags(message: Message, flags: int, listing_id: UUID) -> None:
    buttons = tuple(
        (f"{'☑' if flags & (1 << index) else '☐'} {label}", f"drf:flag:{index}")
        for index, label in enumerate(_SHARING)
    )
    save = (("Сохранить", "drf:flag:save"),) if flags else ()
    await prompt(
        message,
        "Выберите способы прямой связи.",
        *buttons,
        *save,
        listing_id=listing_id,
    )


async def photos(message: Message, count: int, listing_id: UUID) -> None:
    save = (("Сохранить фотографии", "drf:photos:save"),) if count else ()
    await prompt(
        message,
        f"Отправьте до 10 новых фотографий. Выбрано: {count}.",
        *save,
        listing_id=listing_id,
    )


def _preview(value: str | None, limit: int) -> str:
    if value is None:
        return "не указано"
    # Count escaped UTF-16 units before adding the optional ellipsis.
    parts: list[str] = []
    remaining = limit
    for character in value:
        escaped = escape(character)
        remaining -= len(escaped) + (ord(character) > 0xFFFF)
        if remaining < 0:
            parts.append("…")
            break
        parts.append(escaped)
    return "".join(parts)


def _location(location: dto.GatewayDraftLocation | None) -> str:
    if location is None:
        return "не указано"
    if location.has_coordinates:
        return "город выбран, координаты сохранены"
    return "город выбран, без координат"


def _price(price: dto.GatewayPrice | None) -> str:
    if price is None:
        return "не указано"
    currency = labels.CURRENCY_LABELS[price.currency]
    period = labels.PERIOD_UNIT_LABELS[price.period_unit]
    return f"{_preview(price.amount, 120)} · {currency} / {period}"


def format_listing_detail(draft: dto.Draft | GatewayEditableListing) -> str:
    contact = draft.contact_preferences
    flags = (contact.share_telegram_username, contact.share_phone, contact.share_email)
    sharing = ", ".join(
        f"{label} — {'да' if enabled else 'нет'}"
        for label, enabled in zip(_SHARING, flags, strict=True)
    )
    category = (
        labels.CATEGORY_LABELS[draft.category] if draft.category else "не указано"
    )
    lines = [
        f"<b>{_preview(draft.title, 720)}</b>",
        f"Описание: {_preview(draft.description, 1400)}",
        f"Условия аренды: {_preview(draft.rental_terms, 1000)}",
        f"Категория: {category}",
        f"Цена: {_price(draft.price)}",
        f"Местоположение: {_location(draft.location)}",
        f"Связь: {labels.CONTACT_MODE_LABELS[contact.mode]}",
        sharing,
        f"Фотографий: {len(draft.photos)}",
    ]
    return "\n".join(lines)


async def show_draft_view(
    message: Message, view: nav.DraftView, *, listing_id: UUID | None = None
) -> None:
    text = escape(view.message)
    key = view.selected_listing_id or listing_id
    buttons = []
    options = view.options
    if view.screen is Screen.DRAFT_LIST:
        buttons = [
            (draft.title, f"drf:open:{draft.listing_id.hex}") for draft in view.drafts
        ]
    elif view.screen is Screen.DRAFT_DETAIL and view.draft:
        text = f"{format_listing_detail(view.draft)}\n\n{text}"
    elif view.screen is Screen.CITY_RESULTS:
        # Inline button labels are plain Telegram text.
        buttons = [
            (city.label, f"drf:city:{city.city_id.hex}")
            for city in view.cities[:_CITY_LIMIT]
        ]
        if len(view.cities) > _CITY_LIMIT:
            text += "\nУточните запрос, чтобы увидеть нужный город."
        if key:
            options = (Action.BACK_TO_DRAFT, *options)
    buttons.extend(
        action_button(action, key) for action in options if action in _TOKENS
    )
    await ui.reply(message, text, *buttons)

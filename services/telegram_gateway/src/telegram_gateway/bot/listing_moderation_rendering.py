"""Private moderation pages and delivery of submitted listing content."""

from html import escape

from aiogram.types import Message

from telegram_gateway.bot import listing_moderation_context as session
from telegram_gateway.bot import rendering as ui
from telegram_gateway.bot.listing_moderation_delivery import (
    InspectionDelivery as InspectionDelivery,
)
from telegram_gateway.bot.listing_moderation_delivery import (
    show_inspection as show_inspection,
)
from telegram_gateway.listings.domain import moderation_navigation as nav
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


async def show_queue(
    message: Message,
    view: ModerationView,
    page: int,
    *,
    enable_admin_lookup: bool = False,
) -> None:
    total = len(view.entries)
    navigation = _navigation(view)
    if enable_admin_lookup:
        navigation.insert(-1, ("Управление объявлением", "alst:lookup"))
    if not total:
        await ui.reply(message, escape(view.message), *navigation)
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
    await ui.reply(message, header, *buttons, *navigation)


async def show_notice(message: Message, view: ModerationView) -> None:
    await ui.reply(message, escape(view.message, quote=True), *_navigation(view))


def _delivery_summary(delivery: InspectionDelivery) -> str:
    if not delivery.is_complete:
        return (
            "Осмотр неполный: не удалось отобразить "
            f"{delivery.failed_photos} из {delivery.total_photos} фотографий."
        )
    if delivery.total_photos == 0:
        return "Фотографии отсутствуют."
    return "Материалы заявки показаны полностью."


def _inspection_buttons(view: ModerationView, token: str | None) -> list[Button]:
    decisions = [
        (action.value, f"{CALLBACK_PREFIX}{action.name.lower()}:{token}")
        for action in view.options
        if token is not None and action in (Action.APPROVE, Action.REJECT)
    ]
    return decisions + _navigation(view)


async def show_inspection_summary(
    message: Message,
    view: ModerationView,
    delivery: InspectionDelivery,
    token: str | None,
) -> None:
    buttons = _inspection_buttons(view, token if delivery.is_complete else None)
    await ui.reply(message, _delivery_summary(delivery), *buttons)


async def show_read_view(
    message: Message,
    view: ModerationView,
    page: int = 1,
    *,
    enable_admin_lookup: bool = False,
) -> None:
    if view.screen is Screen.QUEUE:
        await show_queue(message, view, page, enable_admin_lookup=enable_admin_lookup)
    elif view.screen is Screen.SUBMISSION_DETAIL:
        delivery = await show_inspection(message, view)
        await show_inspection_summary(message, view, delivery, None)
    else:
        await show_notice(message, view)


def cancel_button(token: str) -> Button:
    return Action.CANCEL.value, f"{CALLBACK_PREFIX}cancel:{token}"


async def ask_note(message: Message, token: str) -> None:
    prompt = "Введите необязательную внутреннюю заметку."
    skip = ("Без заметки", f"{CALLBACK_PREFIX}skip:{token}")
    await ui.reply(message, prompt, skip, cancel_button(token))


async def show_step(message: Message, view: ModerationView, token: str) -> None:
    buttons = [cancel_button(token)]
    if view.screen in (Screen.CONFIRM_APPROVAL, Screen.CONFIRM_REJECTION):
        operation = "approve" if view.screen is Screen.CONFIRM_APPROVAL else "reject"
        confirm = f"{CALLBACK_PREFIX}confirm:{operation}:{token}"
        buttons.insert(0, (Action.CONFIRM_DECISION.value, confirm))
    elif view.invalid_field == "internal_note":
        buttons.insert(0, ("Без заметки", f"{CALLBACK_PREFIX}skip:{token}"))
    await ui.reply(message, escape(view.message), *buttons)


async def prompt_decision(
    message: Message, operation: session.Operation, token: str
) -> None:
    if operation == "approve":
        await ask_note(message, token)
        return
    await ui.reply(
        message,
        "Выберите причину отклонения.",
        *(
            (
                nav.REJECTION_REASON_LABELS[reason],
                f"{CALLBACK_PREFIX}reason:{token}:{key}",
            )
            for key, reason in session.REASON_KEYS.items()
        ),
        cancel_button(token),
    )

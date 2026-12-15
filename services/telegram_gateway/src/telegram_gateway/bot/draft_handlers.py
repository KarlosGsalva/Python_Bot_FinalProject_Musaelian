"""Private Telegram listing draft navigation and callback dispatch."""

from dataclasses import dataclass

from aiogram import F, Router
from aiogram.filters import CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message

from telegram_gateway.bot import draft_rendering as render
from telegram_gateway.bot import rendering as ui
from telegram_gateway.bot.draft_steps import DraftStates as States
from telegram_gateway.bot.draft_steps import DraftStep
from telegram_gateway.bot.draft_submission import finish_submission, start_submission
from telegram_gateway.identity.application.entry import EntryInteractionService
from telegram_gateway.identity.contract import GatewayTelegramActor as Actor
from telegram_gateway.listings.application.drafts import ListingDraftInteractionService
from telegram_gateway.listings.domain.draft_navigation import DraftAction as Action
from telegram_gateway.logging import active_correlation_id

_UNAVAILABLE = "Эта кнопка недоступна."
_TEXT = {
    Action.EDIT_TITLE: ("title", "Введите новое название объявления."),
    Action.EDIT_DESCRIPTION: ("description", "Введите описание предмета."),
    Action.EDIT_RENTAL_TERMS: ("rental_terms", "Введите условия аренды."),
}
_PICKER_ACTIONS = {
    Action.EDIT_CATEGORY: ("category", "Выберите категорию."),
    Action.EDIT_PRICE: ("currency", "Выберите валюту."),
    Action.EDIT_CONTACT_PREFERENCES: ("mode", "Выберите способ связи."),
}
_BACK = {
    Action.BACK_TO_DRAFT,
    Action.BACK_TO_DRAFTS,
    Action.BACK_TO_MAIN_MENU,
    Action.RETRY,
}
_CHOICE_STATES = {
    "category": States.selecting_category,
    "currency": States.selecting_currency,
    "period": States.selecting_period,
    "mode": States.selecting_mode,
    "flag": States.selecting_flags,
    "photos": States.waiting_photos,
    "city": States.selecting_city,
    "location": States.waiting_location_coords,
    "catalog": States.waiting_city_query,
}


async def _trusted_message(message: Message) -> dict[str, Actor] | bool:
    actor = ui.extract_trusted_actor(message)
    return {"actor": actor} if actor else False


def create_draft_router(
    draft_service: ListingDraftInteractionService,
    entry_service: EntryInteractionService,
) -> Router:
    router = Router(name="drafts")
    handlers = _DraftHandlers(draft_service, entry_service)
    router.message.filter(StateFilter(States), _trusted_message)
    router.message.register(handlers.input, ~CommandStart())
    router.callback_query.register(
        handlers.callback, (F.data == "nav:my_listings") | F.data.startswith("drf:")
    )
    return router


@dataclass(slots=True)
class _DraftHandlers:
    service: ListingDraftInteractionService
    entry: EntryInteractionService

    async def callback(
        self, query: CallbackQuery, state: FSMContext, raw_state: str | None
    ) -> None:
        actor, message = ui.extract_trusted_actor(query), query.message
        if actor is None or not isinstance(message, Message):
            return
        token = query.data or ""
        data = await state.get_data()
        step = DraftStep(message, state, self.service, actor, data, raw_state)
        if token == "nav:my_listings":
            kind, value = "act", "back_to_drafts"
        else:
            kind, _, value = token.removeprefix("drf:").partition(":")
        if kind in {"act", "open"}:
            await self.navigate(query, step, kind, value)
        elif kind == "sub":
            await finish_submission(query, step, value)
        elif not render.accepts_choice(kind, value) or (
            raw_state is not None and raw_state != _CHOICE_STATES[kind]
        ):
            await query.answer(_UNAVAILABLE)
        elif raw_state is None or step.listing_id is None:
            await query.answer()
            await step.expired()
        else:
            await query.answer()
            await step.choose(step.listing_id, kind, value)

    async def navigate(
        self, query: CallbackQuery, step: DraftStep, kind: str, value: str
    ) -> None:
        navigation = render.navigation(kind, value)
        if navigation is None:
            await query.answer(_UNAVAILABLE)
            return
        action, step.listing_id = navigation
        if step.raw_state is not None and (kind == "open" or action not in _BACK):
            await query.answer(_UNAVAILABLE)
            return
        await query.answer()
        await step.state.clear()
        cid = active_correlation_id()
        if action is Action.BACK_TO_MAIN_MENU:
            menu = await self.entry.handle_start(step.actor, correlation_id=cid)
            await ui.show_view(step.message, menu)
        elif action is Action.CREATE_DRAFT:
            await step.begin(
                States.waiting_create_title, "Введите название объявления."
            )
        elif action is Action.SUBMIT_FOR_MODERATION and step.listing_id is not None:
            await start_submission(step, step.listing_id)
        elif action not in _BACK:
            await self.edit(step, action)
        elif step.listing_id is None:
            view = await self.service.open_drafts(step.actor, correlation_id=cid)
            await step.show(view)
        else:
            await step.update(self.service.open_draft)

    async def edit(self, step: DraftStep, action: Action) -> None:
        if action in _TEXT:
            field, text = _TEXT[action]
            await step.begin(States.waiting_text, text, field=field)
        elif action in _PICKER_ACTIONS:
            kind, text = _PICKER_ACTIONS[action]
            await step.begin(_CHOICE_STATES[kind], text, *render.picker(kind))
        elif action is Action.EDIT_LOCATION:
            await step.begin(
                States.waiting_city_query, "Введите название города.", render.ALL_CITIES
            )
        elif action is Action.EDIT_PHOTOS:
            await step.begin(
                States.waiting_photos,
                "Отправьте до 10 новых фотографий. Выбрано: 0.",
                photos=[],
            )
        else:
            await self.clear_field(step, action)

    async def clear_field(self, step: DraftStep, action: Action) -> None:
        field = action.name.removeprefix("CLEAR_").lower()
        match field:
            case "price" | "location":
                await step.update(getattr(self.service, f"clear_{field}"))
            case "description" | "rental_terms" | "category" | "photos":
                await step.update(
                    getattr(self.service, f"update_{field}"),
                    () if field == "photos" else None,
                )

    async def input(
        self, message: Message, state: FSMContext, raw_state: str, actor: Actor
    ) -> None:
        if raw_state == States.confirming_submission.state:
            return
        data = await state.get_data()
        step = DraftStep(message, state, self.service, actor, data, raw_state)
        key = step.listing_id
        if raw_state == States.waiting_create_title:
            if message.text is not None:
                view = await self.service.create_draft(
                    actor, message.text, correlation_id=active_correlation_id()
                )
                await step.show(view)
        elif key is None:
            await step.expired()
        elif raw_state == States.waiting_location_coords and message.location:
            await step.location(message.location)
        elif raw_state == States.waiting_photos:
            await step.photos(key)
        elif message.text is not None:
            await self.text(step, raw_state, message.text)

    async def text(self, step: DraftStep, raw_state: str, text: str) -> None:
        if raw_state == States.waiting_price_amount:
            await step.price(text)
        elif raw_state in (States.waiting_city_query, States.selecting_city):
            await step.search(text)
        elif raw_state == States.waiting_text:
            field = step.data.get("field")
            if field not in ("title", "description", "rental_terms"):
                await step.expired()
                return
            await step.update(getattr(self.service, f"update_{field}"), text)

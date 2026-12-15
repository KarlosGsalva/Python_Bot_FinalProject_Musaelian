"""Native aiogram callbacks for read-only listing moderation."""

import re
from typing import Literal
from uuid import UUID

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message

from telegram_gateway.bot import listing_moderation_rendering as moderation_ui
from telegram_gateway.bot import rendering as ui
from telegram_gateway.identity.application.entry import EntryInteractionService
from telegram_gateway.listings.application.moderation import (
    ListingModerationInteractionService,
)
from telegram_gateway.listings.domain.moderation_navigation import (
    ModerationAction as Action,
)
from telegram_gateway.logging import active_correlation_id

_MAIN = moderation_ui.ACTION_TOKENS[Action.BACK_TO_MAIN_MENU]
_FIRST_PAGE = {
    moderation_ui.ENTRY_TOKEN,
    moderation_ui.ACTION_TOKENS[Action.REFRESH_QUEUE],
    moderation_ui.ACTION_TOKENS[Action.BACK_TO_QUEUE],
    moderation_ui.ACTION_TOKENS[Action.RETRY],
}
_PAGE_DIGITS = 64 - len(moderation_ui.PAGE_PREFIX)
_PAGE = re.compile(rf"{moderation_ui.PAGE_PREFIX}([1-9][0-9]{{0,{_PAGE_DIGITS - 1}}})")
_OPEN = re.compile(rf"{moderation_ui.OPEN_PREFIX}([a-f0-9]{{32}})")


def _selection(token: str) -> int | UUID | Literal[Action.BACK_TO_MAIN_MENU] | None:
    if token in _FIRST_PAGE:
        return 1
    if token == _MAIN:
        return Action.BACK_TO_MAIN_MENU
    if page := _PAGE.fullmatch(token):
        return int(page[1])
    if submission := _OPEN.fullmatch(token):
        return UUID(hex=submission[1])
    return None


class _ListingModerationHandlers:
    def __init__(
        self,
        moderation_service: ListingModerationInteractionService,
        entry_service: EntryInteractionService,
    ) -> None:
        self.moderation = moderation_service
        self.entry = entry_service

    async def callback(self, query: CallbackQuery, state: FSMContext) -> None:
        actor = ui.extract_trusted_actor(query)
        message = query.message
        if actor is None or not isinstance(message, Message):
            return
        selected = _selection(query.data or "")
        if selected is None:
            await query.answer("Эта кнопка недоступна.")
            return
        await state.clear()
        await query.answer()
        trace = active_correlation_id()
        if selected is Action.BACK_TO_MAIN_MENU:
            entry_view = await self.entry.handle_start(actor, correlation_id=trace)
            await ui.show_view(message, entry_view)
        elif isinstance(selected, UUID):
            view = await self.moderation.open_submission(
                actor, selected, correlation_id=trace
            )
            await moderation_ui.show_read_view(message, view)
        else:
            view = await self.moderation.open_queue(actor, correlation_id=trace)
            await moderation_ui.show_read_view(message, view, selected)


def create_listing_moderation_router(
    moderation_service: ListingModerationInteractionService,
    entry_service: EntryInteractionService,
) -> Router:
    router = Router(name="listing_moderation")
    handlers = _ListingModerationHandlers(moderation_service, entry_service)
    router.callback_query.register(
        handlers.callback,
        (F.data == moderation_ui.ENTRY_TOKEN)
        | F.data.startswith(moderation_ui.CALLBACK_PREFIX),
    )
    return router

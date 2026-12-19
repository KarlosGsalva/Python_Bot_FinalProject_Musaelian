"""Native aiogram routing and complete-inspection gating for listing moderation."""

import re
import secrets
from typing import Literal
from uuid import UUID

from aiogram import F, Router
from aiogram.filters import CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message

from telegram_gateway.bot import listing_moderation_rendering as moderation_ui
from telegram_gateway.bot import rendering as ui
from telegram_gateway.bot.listing_moderation_context import (
    ListingModerationStates,
    parse_callback,
)
from telegram_gateway.bot.listing_moderation_steps import ListingModerationSteps
from telegram_gateway.identity.application.entry import EntryInteractionService
from telegram_gateway.identity.contract import GatewayTelegramActor as Actor
from telegram_gateway.listings.application.moderation import (
    ListingModerationInteractionService,
)
from telegram_gateway.listings.domain.moderation_navigation import (
    ModerationAction as Action,
)
from telegram_gateway.listings.domain.moderation_navigation import (
    ModerationScreen as Screen,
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
        *,
        enable_admin_lookup: bool = False,
    ) -> None:
        self.moderation = moderation_service
        self.enable_admin_lookup = enable_admin_lookup
        self.entry = entry_service
        self.steps = ListingModerationSteps(
            moderation_service, enable_admin_lookup=enable_admin_lookup
        )

    async def callback(self, query: CallbackQuery, state: FSMContext) -> None:
        actor = ui.extract_trusted_actor(query)
        message = query.message
        if actor is None or not isinstance(message, Message):
            return
        token = query.data or ""
        if decision := parse_callback(token):
            await self.steps.callback(query, message, state, actor, decision)
            return
        selected = _selection(token)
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
            await self.inspect(message, state, actor, selected)
        else:
            view = await self.moderation.open_queue(actor, correlation_id=trace)
            await moderation_ui.show_read_view(
                message, view, selected, enable_admin_lookup=self.enable_admin_lookup
            )

    async def inspect(
        self, message: Message, state: FSMContext, actor: Actor, submission_id: UUID
    ) -> None:
        view = await self.moderation.open_submission(
            actor, submission_id, correlation_id=active_correlation_id()
        )
        if view.screen is not Screen.SUBMISSION_DETAIL:
            await moderation_ui.show_notice(message, view)
            return
        delivery = await moderation_ui.show_inspection(message, view)
        token = None
        if delivery.is_complete:
            assert view.entry is not None
            submission = view.entry.submission
            token = secrets.token_hex(8)
            await state.set_state(ListingModerationStates.inspected)
            await state.set_data(
                {
                    "inspection_token": token,
                    "submission_id": submission.submission_id.hex,
                    "content_version": submission.content_version,
                }
            )
        await moderation_ui.show_inspection_summary(message, view, delivery, token)


def create_listing_moderation_router(
    moderation_service: ListingModerationInteractionService,
    entry_service: EntryInteractionService,
    *,
    enable_admin_lookup: bool = False,
) -> Router:
    router = Router(name="listing_moderation")
    handlers = _ListingModerationHandlers(
        moderation_service, entry_service, enable_admin_lookup=enable_admin_lookup
    )
    router.callback_query.register(
        handlers.callback,
        (F.data == moderation_ui.ENTRY_TOKEN)
        | F.data.startswith(moderation_ui.CALLBACK_PREFIX),
    )
    router.message.register(
        handlers.steps.text,
        StateFilter(ListingModerationStates),
        F.text,
        ui.extract_trusted_actor,
        ~CommandStart(),
    )
    return router

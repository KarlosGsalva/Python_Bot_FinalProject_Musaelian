"""State-bound listing identifiers and administrative reasons."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from uuid import UUID

from aiogram import Router
from aiogram.filters import CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State
from aiogram.types import Message

from telegram_gateway.bot import admin_listings_rendering as render
from telegram_gateway.bot import rendering as ui
from telegram_gateway.bot.admin_listings_actions import AdminActions
from telegram_gateway.bot.owner_listings_rendering import valid_token
from telegram_gateway.identity.contract import GatewayTelegramActor as Actor
from telegram_gateway.listings.lifecycle_contract import (
    LifecycleInputError,
    parse_listing_id,
)

type OpenListing = Callable[
    [Message, FSMContext, str | None, Actor, UUID],
    Awaitable[None],
]


async def _trusted_message(message: Message) -> dict[str, Actor] | bool:
    actor = ui.extract_trusted_actor(message)
    return {"actor": actor} if actor is not None else False


@dataclass(slots=True)
class AdminListingInput:
    open_listing: OpenListing

    async def handle_message(
        self, message: Message, state: FSMContext, actor: Actor
    ) -> None:
        token = (await state.get_data()).get("token")
        if not isinstance(token, str) or not valid_token(token):
            await state.clear()
            await render.show_expired(message)
            return

        try:
            listing_id = parse_listing_id((message.text or "").strip())
        except LifecycleInputError:
            await render.ask_listing_id(message, token)
            return

        await state.clear()
        await self.open_listing(message, state, None, actor, listing_id)


def register_listing_input(
    router: Router,
    waiting_state: State,
    open_listing: OpenListing,
    waiting_reason: State,
    actions: AdminActions,
) -> None:
    router.message.register(
        AdminListingInput(open_listing).handle_message,
        StateFilter(waiting_state),
        ~CommandStart(),
        _trusted_message,
    )
    router.message.register(
        actions.reason, StateFilter(waiting_reason), ~CommandStart(), _trusted_message
    )

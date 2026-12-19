"""Native aiogram routing for administrative listing management."""

import secrets
from dataclasses import dataclass
from uuid import UUID

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message

from telegram_gateway.bot import admin_listings_actions as actions
from telegram_gateway.bot import admin_listings_rendering as render
from telegram_gateway.bot import rendering as ui
from telegram_gateway.bot.admin_listings_input import register_listing_input
from telegram_gateway.bot.admin_listings_lookup import AdminListingReader
from telegram_gateway.bot.owner_listings_rendering import valid_token
from telegram_gateway.identity.application.entry import EntryInteractionService
from telegram_gateway.identity.contract import (
    GatewayTelegramActor as Actor,
)
from telegram_gateway.listings.application.lifecycle import (
    ListingLifecycleInteractionService,
)
from telegram_gateway.listings.read_contract import ListingReadGatewayPort
from telegram_gateway.logging import active_correlation_id

_SAFETY_ENTRY = "nav:admin_handle_safety_reports"
_UNAVAILABLE = "Эта кнопка недоступна."


class AdminListingStates(StatesGroup):
    waiting_listing_id = State()
    waiting_reason = State()
    confirming_action = State()


@dataclass(slots=True)
class _AdminListingHandlers:
    reader: AdminListingReader
    mutations: actions.AdminActions

    async def show_menu(
        self, message: Message, state: FSMContext, actor: Actor
    ) -> None:
        await state.clear()
        view = await self.reader.entry_service.handle_start(
            actor, correlation_id=active_correlation_id()
        )
        await ui.show_view(message, view)

    async def begin_lookup(
        self,
        message: Message,
        state: FSMContext,
        raw_state: str | None,
        actor: Actor,
        *,
        safety_entry: bool,
    ) -> None:
        if (
            await self.reader.authorize(
                message, state, raw_state in AdminListingStates, actor
            )
            is None
        ):
            return

        await state.clear()
        token = secrets.token_hex(8)
        await state.set_data({"token": token})
        await state.set_state(AdminListingStates.waiting_listing_id)
        await render.ask_listing_id(message, token, safety_entry=safety_entry)

    async def open_listing(
        self,
        message: Message,
        state: FSMContext,
        raw_state: str | None,
        actor: Actor,
        listing_id: UUID,
        op: str | None = None,
    ) -> None:
        result = await self.reader.read_listing(
            message,
            state,
            actor,
            listing_id,
            clear_session=raw_state in AdminListingStates,
        )
        if result is None:
            return
        view, own = result
        if op and render.ADMIN_ACTIONS[op] in view.options:
            await actions.begin(
                message, state, AdminListingStates.waiting_reason, listing_id, op
            )
        else:
            await render.show_detail(message, view, own)

    async def finish(
        self,
        query: CallbackQuery,
        message: Message,
        state: FSMContext,
        raw_state: str | None,
        actor: Actor,
        parts: list[str],
    ) -> None:
        waiting = raw_state == AdminListingStates.waiting_listing_id.state
        eligible = waiting or raw_state == AdminListingStates.waiting_reason.state
        confirming = parts[0] == "cfm"
        if confirming:
            eligible = raw_state == AdminListingStates.confirming_action.state
        data = await actions.consume(query, state, eligible, parts[-1])
        if data is None:
            return
        if confirming:
            if key := await self.mutations.confirm(message, actor, data, parts[1]):
                await self.open_listing(message, state, None, actor, key)
        elif not valid_token(data.get("token")):
            await render.show_expired(message)
        elif waiting:
            await self.show_menu(message, state, actor)
        elif listing_id := actions.stored_id(data):
            await self.open_listing(message, state, None, actor, listing_id)
        else:
            await render.show_expired(message)

    async def callback(
        self, query: CallbackQuery, state: FSMContext, raw_state: str | None
    ) -> None:
        actor, message = ui.extract_trusted_actor(query), query.message
        if actor is None or not isinstance(message, Message):
            return
        raw = query.data or ""
        parts = ["lookup"] if raw == _SAFETY_ENTRY else render.parse_callback(raw)
        match parts:
            case ["menu"]:
                await query.answer()
                await self.show_menu(message, state, actor)
            case ["lookup"]:
                await query.answer()
                await self.begin_lookup(
                    message, state, raw_state, actor, safety_entry=raw == _SAFETY_ENTRY
                )
            case ["open", _] | ["act", _, _]:
                if raw_state is not None and raw_state not in AdminListingStates:
                    await query.answer(_UNAVAILABLE)
                    return
                await query.answer()
                op = parts[1] if parts[0] == "act" else None
                await self.open_listing(
                    message, state, raw_state, actor, UUID(parts[-1]), op
                )
            case ["can", _] | ["cfm", _, _]:
                await self.finish(query, message, state, raw_state, actor, parts)
            case _:
                await query.answer(_UNAVAILABLE)


def create_admin_listings_router(
    read_port: ListingReadGatewayPort,
    lifecycle_service: ListingLifecycleInteractionService,
    entry_service: EntryInteractionService,
) -> Router:
    router = Router(name="admin_listings")
    reader = AdminListingReader(read_port, lifecycle_service, entry_service)
    mutations = actions.AdminActions(
        lifecycle_service, AdminListingStates.confirming_action
    )
    handlers = _AdminListingHandlers(reader, mutations)
    router.callback_query.register(
        handlers.callback,
        (F.data == _SAFETY_ENTRY) | F.data.startswith("alst:"),
    )
    register_listing_input(
        router,
        AdminListingStates.waiting_listing_id,
        handlers.open_listing,
        AdminListingStates.waiting_reason,
        mutations,
    )
    return router

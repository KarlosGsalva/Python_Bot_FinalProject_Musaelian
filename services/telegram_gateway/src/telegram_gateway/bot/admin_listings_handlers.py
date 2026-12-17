"""Native aiogram routing for administrative listing lookup."""

import secrets
from dataclasses import dataclass
from uuid import UUID

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message

from telegram_gateway.bot import admin_listings_rendering as render
from telegram_gateway.bot import rendering as ui
from telegram_gateway.bot.admin_listings_input import register_listing_input
from telegram_gateway.bot.admin_listings_lookup import AdminListingReader
from telegram_gateway.bot.owner_listings_rendering import valid_token
from telegram_gateway.identity.application.entry import EntryInteractionService
from telegram_gateway.identity.contract import (
    GatewayAdminPermission as Permission,
)
from telegram_gateway.identity.contract import (
    GatewayTelegramActor as Actor,
)
from telegram_gateway.identity.contract import (
    GatewayUserSummary,
)
from telegram_gateway.identity.domain.navigation import NavigationScreen
from telegram_gateway.listings.application.lifecycle import (
    ListingLifecycleInteractionService,
)
from telegram_gateway.listings.read_contract import ListingReadGatewayPort
from telegram_gateway.logging import active_correlation_id

_SAFETY_ENTRY = "nav:admin_handle_safety_reports"
_UNAVAILABLE = "Эта кнопка недоступна."
_STALE = "Эта кнопка устарела или недоступна."
_PERMISSIONS = {
    Permission.MODERATE_LISTINGS,
    Permission.HANDLE_SAFETY_REPORTS,
}


class AdminListingStates(StatesGroup):
    waiting_listing_id = State()


@dataclass(slots=True)
class _AdminListingHandlers:
    reader: AdminListingReader
    entry_service: EntryInteractionService

    async def authorize(
        self,
        message: Message,
        state: FSMContext,
        raw_state: str | None,
        actor: Actor,
    ) -> GatewayUserSummary | None:
        view = await self.entry_service.handle_start(
            actor, correlation_id=active_correlation_id()
        )
        user = view.user
        registered = view.screen is NavigationScreen.MAIN_MENU and user is not None
        if (
            registered
            and user is not None
            and not _PERMISSIONS.isdisjoint(user.permissions)
        ):
            return user

        if raw_state == AdminListingStates.waiting_listing_id.state:
            await state.clear()
        await ui.show_view(message, view, denied=registered)
        return None

    async def show_menu(
        self, message: Message, state: FSMContext, actor: Actor
    ) -> None:
        await state.clear()
        view = await self.entry_service.handle_start(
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
        if await self.authorize(message, state, raw_state, actor) is None:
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
    ) -> None:
        user = await self.authorize(message, state, raw_state, actor)
        if user is None:
            return

        await self.reader.show_listing(
            message,
            state,
            actor,
            listing_id,
            user,
            clear_session=raw_state in AdminListingStates,
        )

    async def cancel(
        self,
        query: CallbackQuery,
        message: Message,
        state: FSMContext,
        raw_state: str | None,
        actor: Actor,
        token: str,
    ) -> None:
        if raw_state != AdminListingStates.waiting_listing_id.state:
            await query.answer(_STALE)
            return

        stored = (await state.get_data()).get("token")
        if not valid_token(stored):
            await query.answer()
            await state.clear()
            await render.show_expired(message)
        elif stored != token:
            await query.answer(_STALE)
        else:
            await query.answer()
            await self.show_menu(message, state, actor)

    async def callback(
        self, query: CallbackQuery, state: FSMContext, raw_state: str | None
    ) -> None:
        actor, message = ui.extract_trusted_actor(query), query.message
        if actor is None or not isinstance(message, Message):
            return
        raw = query.data or ""
        safety_entry = raw == _SAFETY_ENTRY
        parts = ["lookup"] if safety_entry else render.parse_callback(raw)
        match parts:
            case ["menu"]:
                await query.answer()
                await self.show_menu(message, state, actor)
            case ["lookup"]:
                await query.answer()
                await self.begin_lookup(
                    message, state, raw_state, actor, safety_entry=safety_entry
                )
            case ["open", identifier]:
                if raw_state is not None and raw_state not in AdminListingStates:
                    await query.answer(_UNAVAILABLE)
                    return
                await query.answer()
                await self.open_listing(
                    message, state, raw_state, actor, UUID(hex=identifier)
                )
            case ["can", token]:
                await self.cancel(query, message, state, raw_state, actor, token)
            case _:
                await query.answer(_UNAVAILABLE)


def create_admin_listings_router(
    read_port: ListingReadGatewayPort,
    lifecycle_service: ListingLifecycleInteractionService,
    entry_service: EntryInteractionService,
) -> Router:
    router = Router(name="admin_listings")
    reader = AdminListingReader(read_port, lifecycle_service)
    handlers = _AdminListingHandlers(reader, entry_service)
    router.callback_query.register(
        handlers.callback,
        (F.data == _SAFETY_ENTRY) | F.data.startswith("alst:"),
    )
    register_listing_input(
        router, AdminListingStates.waiting_listing_id, handlers.open_listing
    )
    return router

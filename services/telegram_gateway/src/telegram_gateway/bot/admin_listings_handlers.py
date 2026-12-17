"""Native aiogram routing for administrative listing lookup."""

import secrets
from dataclasses import dataclass

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message

from telegram_gateway.bot import admin_listings_rendering as render
from telegram_gateway.bot import rendering as ui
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
_PERMISSIONS = {
    Permission.MODERATE_LISTINGS,
    Permission.HANDLE_SAFETY_REPORTS,
}


class AdminListingStates(StatesGroup):
    waiting_listing_id = State()


@dataclass(slots=True)
class _AdminListingHandlers:
    read_port: ListingReadGatewayPort
    lifecycle_service: ListingLifecycleInteractionService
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

    async def callback(
        self, query: CallbackQuery, state: FSMContext, raw_state: str | None
    ) -> None:
        actor, message = ui.extract_trusted_actor(query), query.message
        if actor is None or not isinstance(message, Message):
            return
        raw = query.data or ""
        safety_entry = raw == _SAFETY_ENTRY
        parts = ["lookup"] if safety_entry else render.parse_callback(raw)
        if parts != ["lookup"]:
            await query.answer(_UNAVAILABLE)
            return
        await query.answer()
        if await self.authorize(message, state, raw_state, actor) is None:
            return

        await state.clear()
        token = secrets.token_hex(8)
        await state.set_data({"token": token})
        await state.set_state(AdminListingStates.waiting_listing_id)
        await render.ask_listing_id(message, token, safety_entry=safety_entry)


def create_admin_listings_router(
    read_port: ListingReadGatewayPort,
    lifecycle_service: ListingLifecycleInteractionService,
    entry_service: EntryInteractionService,
) -> Router:
    router = Router(name="admin_listings")
    handlers = _AdminListingHandlers(read_port, lifecycle_service, entry_service)
    router.callback_query.register(
        handlers.callback,
        (F.data == _SAFETY_ENTRY) | F.data.startswith("alst:"),
    )
    return router

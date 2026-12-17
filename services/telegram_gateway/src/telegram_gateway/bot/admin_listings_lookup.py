"""Authorized administrative listing reads and rendering."""

from dataclasses import dataclass
from uuid import UUID

from aiogram.fsm.context import FSMContext
from aiogram.types import Message

from telegram_gateway.bot import admin_listings_rendering as render
from telegram_gateway.identity.contract import (
    GatewayAdminPermission as Permission,
)
from telegram_gateway.identity.contract import (
    GatewayContractError,
    GatewayUserSummary,
)
from telegram_gateway.identity.contract import (
    GatewayTelegramActor as Actor,
)
from telegram_gateway.listings.application.lifecycle import (
    ListingLifecycleInteractionService,
)
from telegram_gateway.listings.domain.lifecycle_navigation import (
    LifecycleView,
)
from telegram_gateway.listings.moderation_responses import (
    GatewayModerationListingState,
)
from telegram_gateway.listings.read_contract import ListingReadGatewayPort
from telegram_gateway.logging import active_correlation_id


@dataclass(slots=True)
class AdminListingReader:
    read_port: ListingReadGatewayPort
    lifecycle_service: ListingLifecycleInteractionService

    def _select_view(
        self,
        listing: GatewayModerationListingState,
        user: GatewayUserSummary,
    ) -> tuple[LifecycleView, bool]:
        own = listing.owner_user_id == user.user_id
        view = self.lifecycle_service.select_admin_actions(
            listing,
            can_moderate_listings=Permission.MODERATE_LISTINGS in user.permissions,
            can_handle_safety_reports=Permission.HANDLE_SAFETY_REPORTS
            in user.permissions,
            is_own_listing=own,
        )
        return view, own

    async def show_listing(
        self,
        message: Message,
        state: FSMContext,
        actor: Actor,
        listing_id: UUID,
        user: GatewayUserSummary,
        *,
        clear_session: bool,
    ) -> None:
        try:
            listing = await self.read_port.get_admin_listing_state(
                actor, listing_id, correlation_id=active_correlation_id()
            )
        except GatewayContractError as error:
            if clear_session:
                await state.clear()
            await render.show_read_error(message, error.code)
            return

        view, own = self._select_view(listing, user)
        if clear_session:
            await state.clear()
        await render.show_detail(message, view, own)

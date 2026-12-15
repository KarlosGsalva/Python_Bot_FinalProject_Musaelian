"""Native aiogram routing for the private owner listing hub."""

from dataclasses import dataclass
from functools import partial
from uuid import UUID

from aiogram import F, Router
from aiogram.filters import CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message

from telegram_gateway.bot import owner_listings_rendering as render
from telegram_gateway.bot import rendering as ui
from telegram_gateway.bot.owner_listings_actions import (
    OwnerListingActions,
    OwnerListingStates,
    OwnerListingStep,
)
from telegram_gateway.identity.application.entry import EntryInteractionService
from telegram_gateway.identity.contract import GatewayContractError
from telegram_gateway.listings.application.drafts import ListingDraftInteractionService
from telegram_gateway.listings.application.lifecycle import (
    ListingLifecycleInteractionService,
)
from telegram_gateway.listings.read_contract import ListingReadGatewayPort
from telegram_gateway.logging import active_correlation_id

_ENTRY = "nav:my_listings"
_DRAFTS_BACK = "drf:act:back_to_drafts"
_UNAVAILABLE = "Эта кнопка недоступна."


def create_owner_listings_router(
    read_port: ListingReadGatewayPort,
    lifecycle_service: ListingLifecycleInteractionService,
    draft_service: ListingDraftInteractionService,
    entry_service: EntryInteractionService,
) -> Router:
    router = Router(name="owner_listings")
    handlers = _OwnerListingHandlers(
        OwnerListingActions(read_port, lifecycle_service, draft_service), entry_service
    )
    router.callback_query.register(
        handlers.callback,
        (F.data == _ENTRY) | (F.data == _DRAFTS_BACK) | F.data.startswith("olst:"),
    )
    router.message.register(
        _ignore_message,
        StateFilter(OwnerListingStates),
        ~CommandStart(),
        ui.extract_trusted_actor,
    )
    return router


async def _ignore_message(message: Message) -> None:
    """Keep the current confirmation available for its inline buttons."""


@dataclass(slots=True)
class _OwnerListingHandlers:
    actions: OwnerListingActions
    entry: EntryInteractionService

    async def callback(
        self, query: CallbackQuery, state: FSMContext, raw_state: str | None
    ) -> None:
        actor, message = ui.extract_trusted_actor(query), query.message
        if actor is None or not isinstance(message, Message):
            return
        raw = query.data or ""
        owner_entry = raw in {_ENTRY, _DRAFTS_BACK}
        parts = render.parse_callback(render.BACK_LIST[1] if owner_entry else raw)
        if parts is None:
            await query.answer(_UNAVAILABLE)
            return
        step = OwnerListingStep(query, message, actor, state, raw_state)
        if parts[0] == "cfm":
            await self.actions.finish_owner_action(step, parts[1], parts[2])
            return
        top_level = owner_entry or parts == ["menu"]
        confirming = raw_state == OwnerListingStates.confirming_action.state
        if not top_level and raw_state is not None and not confirming:
            await query.answer(_UNAVAILABLE)
            return
        await query.answer()
        if top_level or (confirming and parts[0] != "act"):
            await state.clear()
        await self.navigate(step, parts)

    async def navigate(self, step: OwnerListingStep, parts: list[str]) -> None:
        match parts:
            case ["list", key, offset]:
                await self.open_listings(step, key, int(offset))
            case ["open", identifier]:
                await self.actions.open_listing(step, UUID(hex=identifier))
            case ["act", operation, identifier]:
                await self.actions.start_owner_action(
                    step, operation, UUID(hex=identifier)
                )
            case ["menu"]:
                view = await self.entry.handle_start(
                    step.actor, correlation_id=active_correlation_id()
                )
                await ui.show_view(step.message, view)

    async def open_listings(
        self, step: OwnerListingStep, key: str, offset: int
    ) -> None:
        status, _ = render.FILTERS[key]
        read = partial(
            self.actions.read_port.list_own_listings,
            step.actor,
            status=status,
            limit=render.PAGE_SIZE,
            correlation_id=active_correlation_id(),
        )
        try:
            page = await read(offset=offset)
            if offset > 0 and not page.listings:
                page = await read(offset=0)
        except GatewayContractError as error:
            await render.show_read_error(step.message, error.code)
            return
        await render.show_owner_list(step.message, page, key)

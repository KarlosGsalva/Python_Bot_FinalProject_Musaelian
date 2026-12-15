"""Native aiogram routing for the private owner listing hub."""

from dataclasses import dataclass
from functools import partial
from uuid import UUID

from aiogram import F, Router
from aiogram.filters import CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message

from telegram_gateway.bot import owner_edit_rendering as edits
from telegram_gateway.bot import owner_listings_rendering as render
from telegram_gateway.bot import rendering as ui
from telegram_gateway.bot.owner_edit_context import FIELDS, EditSession
from telegram_gateway.bot.owner_edit_context import OwnerEditStates as Edit
from telegram_gateway.bot.owner_edit_steps import EditStep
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
_STALE = "Эта кнопка устарела или недоступна."


def create_owner_listings_router(
    read_port: ListingReadGatewayPort,
    lifecycle_service: ListingLifecycleInteractionService,
    draft_service: ListingDraftInteractionService,
    entry_service: EntryInteractionService,
) -> Router:
    router = Router(name="owner_listings")
    handlers = OwnerEditFlow(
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
    router.message.register(
        handlers.handle_message,
        StateFilter(Edit),
        ~CommandStart(),
        ui.extract_trusted_actor,
    )
    return router


async def _ignore_message(message: Message) -> None:
    """Keep the current confirmation available for its inline buttons."""


@dataclass(slots=True)
class OwnerEditFlow:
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
        parts = edits.parse_edit_callback(raw) or render.parse_callback(
            render.BACK_LIST[1] if owner_entry else raw
        )
        if parts is None:
            await query.answer(_UNAVAILABLE)
            return
        step = OwnerListingStep(query, message, actor, state, raw_state)
        if parts[0] == "cfm":
            await self.actions.finish_owner_action(step, parts[1], parts[2])
        elif parts[0] in ("ef", "clr", "ec"):
            await self.handle_edit_callback(step, parts)
        else:
            await self.route_owner(step, parts, owner_entry or parts == ["menu"])

    async def route_owner(
        self, step: OwnerListingStep, parts: list[str], top_level: bool
    ) -> None:
        raw_state = step.raw_state
        owner_state = raw_state in OwnerListingStates or raw_state in Edit
        if not (top_level or owner_state or raw_state is None):
            await step.query.answer(_UNAVAILABLE)
            return
        await step.query.answer()
        if top_level or raw_state in Edit or owner_state and parts[0] != "act":
            await step.state.clear()
        await self.navigate(step, parts)

    async def navigate(self, step: OwnerListingStep, parts: list[str]) -> None:
        match parts:
            case ["edit", identifier]:
                await self.open_editor(step, UUID(hex=identifier))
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

    async def open_editor(self, step: OwnerListingStep, listing_id: UUID) -> None:
        view = await self.actions.read_detail(step, listing_id, require_edit=True)
        if view and view.editable_listing:
            session = EditSession(listing_id, Edit.choosing_field, {})
            await session.move(step.state, Edit.choosing_field)
            await edits.show_edit_menu(
                step.message, view.editable_listing, session.data["token"]
            )

    async def handle_edit_callback(
        self, route: OwnerListingStep, parts: list[str]
    ) -> None:
        op, kind, token, *value = parts
        expected = edits.CALLBACK_STEPS[kind] if op == "ec" else Edit.choosing_field
        data = (
            await route.state.get_data() if route.raw_state == expected.state else None
        )
        if data is None or (
            render.valid_token(data.get("token")) and data["token"] != token
        ):
            await route.query.answer(_STALE)
            return
        await route.query.answer()
        session = EditSession.load(expected, data)
        if session is None:
            await edits.expire(route.message, route.state)
            return
        step = EditStep(self.actions, route.message, route.actor, route.state, session)
        if op == "ec":
            await step.choice(kind, *value)
        elif await self.actions.read_detail(
            route, session.listing_id, require_edit=True
        ):
            field, _ = FIELDS[kind]
            if op == "ef":
                await step.start(field)
            else:
                empty = () if field == "photos" else None
                await step.commit(field, lambda: empty, clear=True)

    async def handle_message(
        self, message: Message, state: FSMContext, raw_state: str
    ) -> None:
        actor = ui.extract_trusted_actor(message)
        if actor is None:
            return
        stage = next(item for item in Edit.__all_states__ if item == raw_state)
        if session := EditSession.load(stage, await state.get_data()):
            await EditStep(self.actions, message, actor, state, session).collect()
        else:
            await edits.expire(message, state)

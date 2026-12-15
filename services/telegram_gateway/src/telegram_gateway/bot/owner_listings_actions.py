"""Single-use owner confirmations and authoritative detail reads."""

import secrets
from dataclasses import dataclass
from html import escape
from uuid import UUID

from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message

from telegram_gateway.bot import owner_listings_rendering as render
from telegram_gateway.bot import rendering as ui
from telegram_gateway.bot.draft_rendering import read_id
from telegram_gateway.bot.draft_submission import submission_confirmation_text
from telegram_gateway.identity.contract import GatewayContractError
from telegram_gateway.identity.contract import GatewayTelegramActor as Actor
from telegram_gateway.listings.application.drafts import ListingDraftInteractionService
from telegram_gateway.listings.application.lifecycle import (
    ListingLifecycleInteractionService,
)
from telegram_gateway.listings.domain.lifecycle_navigation import Action, LifecycleView
from telegram_gateway.listings.read_contract import ListingReadGatewayPort
from telegram_gateway.logging import active_correlation_id

_STALE = "Эта кнопка устарела или недоступна."


class OwnerListingStates(StatesGroup):
    confirming_action = State()


@dataclass(slots=True)
class OwnerListingStep:
    query: CallbackQuery
    message: Message
    actor: Actor
    state: FSMContext
    raw_state: str | None


@dataclass(slots=True)
class OwnerListingActions:
    read_port: ListingReadGatewayPort
    lifecycle_service: ListingLifecycleInteractionService
    draft_service: ListingDraftInteractionService

    async def read_detail(
        self, step: OwnerListingStep, listing_id: UUID, *, require_edit: bool = False
    ) -> LifecycleView | None:
        try:
            listing = await self.read_port.get_own_listing(
                step.actor, listing_id, correlation_id=active_correlation_id()
            )
        except GatewayContractError as error:
            if require_edit:
                await step.state.clear()
            await render.show_read_error(step.message, error.code)
            return None
        view = self.lifecycle_service.select_owner_actions(listing)
        if require_edit and Action.EDIT not in view.options:
            await step.state.clear()
            await render.show_owner_detail(step.message, view)
            return None
        return view

    async def open_listing(self, step: OwnerListingStep, listing_id: UUID) -> None:
        if view := await self.read_detail(step, listing_id):
            await render.show_owner_detail(step.message, view)

    def confirmation_text(
        self, op: str, view: LifecycleView, listing_id: UUID
    ) -> str | None:
        listing = view.editable_listing
        if listing is None:
            return None
        if op == "submit":
            return (
                submission_confirmation_text(listing.title)
                if render.can_submit(listing)
                else None
            )
        if render.OWNER_ACTIONS[op] not in view.options:
            return None
        prepare = {
            "withdraw": self.lifecycle_service.prepare_withdrawal,
            "unpublish": self.lifecycle_service.prepare_owner_unpublish,
            "republish": self.lifecycle_service.prepare_republish,
        }[op]
        return escape(prepare(listing_id).message)

    async def start_owner_action(
        self, step: OwnerListingStep, op: str, listing_id: UUID
    ) -> None:
        view = await self.read_detail(step, listing_id)
        if step.raw_state == OwnerListingStates.confirming_action.state:
            await step.state.clear()
        if view is None:
            return
        text = self.confirmation_text(op, view, listing_id)
        if text is None:
            await render.show_owner_detail(step.message, view)
            return
        token = secrets.token_hex(8)
        await step.state.set_data(
            {"listing_id": listing_id.hex, "operation": op, "token": token}
        )
        await step.state.set_state(OwnerListingStates.confirming_action)
        await ui.reply(
            step.message,
            text,
            (Action.CONFIRM_ACTION.value, f"olst:cfm:ok:{token}"),
            (Action.CANCEL.value, f"olst:cfm:no:{token}"),
        )

    async def finish_owner_action(
        self, step: OwnerListingStep, decision: str, token: str
    ) -> None:
        if step.raw_state != OwnerListingStates.confirming_action.state:
            await step.query.answer(_STALE)
            return
        data = await step.state.get_data()
        stored_token, op = data.get("token"), data.get("operation")
        valid = render.valid_token(stored_token)
        if valid and stored_token != token:
            await step.query.answer(_STALE)
            return
        await step.query.answer()
        listing_id = read_id(data.get("listing_id"))
        valid_op = isinstance(op, str) and (
            op == "submit" or op in render.OWNER_ACTIONS
        )
        await step.state.clear()
        if not valid or listing_id is None or not valid_op:
            await ui.reply(
                step.message,
                "Сеанс подтверждения истёк. Откройте список объявлений заново.",
                render.BACK_LIST,
            )
        elif decision == "no":
            await self.open_listing(step, listing_id)
        else:
            await self.execute(step, op, listing_id)

    async def execute(self, step: OwnerListingStep, op: str, listing_id: UUID) -> None:
        cid = active_correlation_id()
        if op == "submit":
            view = await self.draft_service.submit_draft(
                step.actor, listing_id, correlation_id=cid
            )
            await ui.reply(
                step.message,
                escape(view.message),
                render.back_to_listing(listing_id),
                render.BACK_LIST,
            )
            return
        mutate = {
            "withdraw": self.lifecycle_service.withdraw_submission,
            "unpublish": self.lifecycle_service.unpublish_as_owner,
            "republish": self.lifecycle_service.republish_listing,
        }[op]
        result = await mutate(step.actor, listing_id, correlation_id=cid)
        await render.show_lifecycle_result(step.message, result)

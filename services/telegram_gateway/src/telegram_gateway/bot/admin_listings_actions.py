"""Ephemeral administrative listing actions."""

import re
import secrets
from dataclasses import dataclass
from html import escape
from uuid import UUID

from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State
from aiogram.types import CallbackQuery, Message

from telegram_gateway.bot import admin_listings_rendering as render
from telegram_gateway.bot import rendering as ui
from telegram_gateway.bot.owner_listings_rendering import valid_token
from telegram_gateway.identity.contract import GatewayTelegramActor as Actor
from telegram_gateway.listings.application.lifecycle import (
    ListingLifecycleInteractionService as Service,
)
from telegram_gateway.listings.domain.lifecycle_navigation import LifecycleView, Screen
from telegram_gateway.listings.lifecycle_contract import LifecycleOperation
from telegram_gateway.listings.lifecycle_labels import CORRECTION_HINTS
from telegram_gateway.logging import active_correlation_id


async def begin(
    message: Message, state: FSMContext, waiting: State, listing_id: UUID, op: str
) -> None:
    token = secrets.token_hex(8)
    await state.set_data(
        {"listing_id": listing_id.hex, "operation": op, "token": token}
    )
    await state.set_state(waiting)
    await ui.reply(message, CORRECTION_HINTS["reason"], ("Отмена", f"alst:can:{token}"))


def stored_id(data: dict[str, object]) -> UUID | None:
    key = data.get("listing_id")
    return (
        UUID(key)
        if isinstance(key, str) and re.fullmatch("[0-9a-f]{32}", key)
        else None
    )


async def consume(
    query: CallbackQuery, state: FSMContext, eligible: bool, token: str
) -> dict[str, object] | None:
    data = await state.get_data() if eligible else {}
    stored = data.get("token")
    if not eligible or (valid_token(stored) and stored != token):
        await query.answer("Эта кнопка устарела или недоступна.")
        return None
    await state.clear()
    await query.answer()
    return data


@dataclass(slots=True)
class AdminActions:
    service: Service
    confirming: State

    def prepare(self, data: dict[str, object], reason: str) -> LifecycleView | None:
        listing_id = stored_id(data)
        op = data.get("operation")
        if (
            listing_id is None
            or not isinstance(op, str)
            or op not in render.ADMIN_ACTIONS
        ):
            return None
        prepare = {
            "unpublish": self.service.prepare_admin_unpublish,
            "restrict": self.service.prepare_restrict,
            "unrestrict": self.service.prepare_unrestrict,
        }
        return prepare[op](listing_id, reason=reason)

    async def reason(self, message: Message, state: FSMContext) -> None:
        data = await state.get_data()
        token = data.get("token")
        view = self.prepare(data, message.text or "")
        if not valid_token(token) or view is None:
            await state.clear()
            await render.show_expired(message)
            return
        if view.screen is not Screen.CONFIRM_ACTION:
            await ui.reply(
                message, escape(view.message), ("Отмена", f"alst:can:{token}")
            )
            return
        request = view.pending_unpublish or view.pending_restriction
        assert request is not None
        token = secrets.token_hex(8)
        await state.set_data(
            {
                "operation": data["operation"],
                "listing_id": request.listing_id.hex,
                "token": token,
                "reason": request.reason,
            }
        )
        await state.set_state(self.confirming)
        await render.show_confirmation(message, request.listing_id, view, token)

    async def confirm(
        self, message: Message, actor: Actor, data: dict[str, object], decision: str
    ) -> UUID | None:
        reason = data.get("reason")
        view = self.prepare(data, reason) if isinstance(reason, str) else None
        if (
            not valid_token(data.get("token"))
            or view is None
            or view.screen is not Screen.CONFIRM_ACTION
        ):
            await render.show_expired(message)
            return None
        if decision == "no":
            return view.selected_listing_id
        result = await self.execute(actor, view)
        await render.show_action_result(message, result)
        return None

    async def execute(self, actor: Actor, view: LifecycleView) -> LifecycleView:
        service = self.service
        trace = active_correlation_id()
        if view.pending_unpublish is not None:
            result = await service.unpublish_as_admin(
                actor, view.pending_unpublish, correlation_id=trace
            )
        else:
            assert view.pending_restriction is not None
            command = (
                service.restrict_listing
                if view.operation is LifecycleOperation.RESTRICT
                else service.unrestrict_listing
            )
            result = await command(
                actor, view.pending_restriction, correlation_id=trace
            )
        return result

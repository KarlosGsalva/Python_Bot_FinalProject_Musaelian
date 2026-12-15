"""Collect one field and consume its session before sending a lifecycle PATCH."""

from collections.abc import Callable
from dataclasses import dataclass
from math import isfinite
from typing import Any

from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State
from aiogram.types import Location, Message

from telegram_gateway.bot import owner_edit_rendering as render
from telegram_gateway.bot.owner_edit_context import START_STEPS, EditSession, Steps
from telegram_gateway.bot.owner_listings_actions import OwnerListingActions
from telegram_gateway.bot.owner_listings_rendering import show_lifecycle_result
from telegram_gateway.identity.contract import GatewayTelegramActor as Actor
from telegram_gateway.listings import draft_contract as dto
from telegram_gateway.listings.domain.draft_navigation import DraftField
from telegram_gateway.listings.domain.lifecycle_navigation import Screen
from telegram_gateway.listings.draft_labels import CORRECTION_HINTS
from telegram_gateway.listings.draft_values import parse_location, parse_photos
from telegram_gateway.logging import active_correlation_id


@dataclass(slots=True)
class EditStep:
    services: OwnerListingActions
    message: Message
    actor: Actor
    state: FSMContext
    session: EditSession

    async def begin(self, step: State, *, hint: str = "", **data: object) -> None:
        await self.session.move(self.state, step, **data)
        await render.show_edit_prompt(self.message, self.session, hint)

    async def start(self, field: DraftField, *, hint: str = "") -> None:
        stage = START_STEPS[field]
        data = {"field": field} if stage == Steps.waiting_text else {}
        if stage == Steps.waiting_photos:
            data = {"photos": []}
        await self.begin(stage, hint=hint, **data)

    async def commit(
        self,
        field: DraftField,
        build_value: Callable[..., Any],
        *args: object,
        clear: bool = False,
    ) -> None:
        hint = CORRECTION_HINTS[field]
        try:
            request = dto.Edit(**{field: build_value(*args)})
        except ValueError:
            await render.show_edit_prompt(self.message, self.session, hint)
            return
        await self.state.clear()
        edit = self.services.lifecycle_service.edit_listing
        view = await edit(
            self.actor,
            self.session.listing_id,
            request,
            field=field,
            correlation_id=active_correlation_id(),
        )
        if view.screen is not Screen.INPUT_CORRECTION or clear:
            await show_lifecycle_result(self.message, view)
        elif field == "price":
            await self.amount(self.session.data["period_unit"], hint)
        else:
            await self.start(field, hint=hint)

    async def amount(self, period: str, hint: str = "") -> None:
        data = {"currency": self.session.data["currency"], "period_unit": period}
        await self.begin(Steps.waiting_price_amount, hint=hint, **data)

    async def search(self, query: str | None) -> None:
        view = await self.services.draft_service.search_cities(
            self.actor, query=query, correlation_id=active_correlation_id()
        )
        if not view.cities:
            await self.begin(Steps.waiting_city_query, hint=view.message)
            return
        await self.session.move(self.state, Steps.selecting_city)
        await render.show_edit_prompt(
            self.message, self.session, view.message, cities=view.cities
        )

    async def location(self, point: Location | None = None) -> None:
        coordinates = (None, None)
        if point is not None:
            if not (isfinite(point.latitude) and isfinite(point.longitude)):
                hint = CORRECTION_HINTS["location"]
                await render.show_edit_prompt(self.message, self.session, hint)
                return
            coordinates = f"{point.latitude:.6f}", f"{point.longitude:.6f}"
        city = self.session.data["city_id"]
        await self.commit("location", parse_location, city, *coordinates)

    async def contact(self, choice: str) -> None:
        data = self.session.data
        if choice == "IN_BOT_ONLY":
            await self.commit("contact_preferences", dto.GatewayContactPreferences)
        elif choice == "IN_BOT_AND_DIRECT":
            await self.begin(Steps.selecting_flags, flags=0)
        elif choice == "save" and data["flags"]:
            sharing = [bool(data["flags"] & bit) for bit in (1, 2, 4)]
            mode = dto.GatewayContactMode.IN_BOT_AND_DIRECT
            value = dto.GatewayContactPreferences(mode, *sharing)
            await self.commit("contact_preferences", lambda: value)
        else:
            if choice != "save":
                data["flags"] ^= 1 << int(choice)
                await self.state.update_data(flags=data["flags"])
            await render.show_edit_prompt(self.message, self.session)

    async def photos(self, *, save: bool = False) -> None:
        data, images = self.session.data, self.message.photo
        pending = data["photos"]
        if save and pending:
            await self.commit("photos", parse_photos, pending)
            return
        file_id = images[-1].file_id if images else ""
        if file_id and len(pending) < 10 and file_id not in pending:
            data["photos"] = [*pending, file_id]
            await self.state.update_data(photos=data["photos"])
        await render.show_edit_prompt(self.message, self.session)

    async def choice(self, kind: str, value: str = "") -> None:
        match kind:
            case "cat":
                await self.commit("category", dto.GatewayListingCategory, value)
            case "cur":
                await self.begin(Steps.selecting_period, currency=value)
            case "per":
                await self.amount(value)
            case "all":
                await self.search(None)
            case "c":
                await self.begin(Steps.waiting_location_coords, city_id=value)
            case "cityonly":
                await self.location()
            case "mode" | "flag":
                await self.contact(value)
            case "photos":
                await self.photos(save=True)

    async def collect(self) -> None:
        match self.session.step:
            case Steps.waiting_text if self.message.text is not None:
                await self.commit(self.session.data["field"], lambda: self.message.text)
            case Steps.waiting_price_amount:
                data = self.session.data
                currency = dto.GatewayCurrency(data["currency"])
                period = dto.GatewayRentalPeriodUnit(data["period_unit"])
                await self.commit(
                    "price", dto.GatewayPrice, self.message.text or "", currency, period
                )
            case Steps.waiting_city_query | Steps.selecting_city if self.message.text:
                await self.search(self.message.text)
            case Steps.waiting_location_coords if self.message.location:
                await self.location(self.message.location)
            case Steps.waiting_photos:
                await self.photos()

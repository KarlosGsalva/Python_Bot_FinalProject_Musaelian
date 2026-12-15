"""State and transitions for collecting one draft edit."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from math import isfinite
from uuid import UUID

from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import Location, Message

from telegram_gateway.bot import draft_rendering as render
from telegram_gateway.bot import rendering as ui
from telegram_gateway.identity.contract import GatewayTelegramActor as Actor
from telegram_gateway.listings import draft_contract as dto
from telegram_gateway.listings.application.drafts import ListingDraftInteractionService
from telegram_gateway.listings.domain import draft_navigation as nav
from telegram_gateway.logging import active_correlation_id

type DraftUpdate = Callable[..., Awaitable[nav.DraftView]]


class DraftStates(StatesGroup):
    waiting_create_title = State()
    waiting_text = State()
    selecting_category = State()
    selecting_currency = State()
    selecting_period = State()
    waiting_price_amount = State()
    waiting_city_query = State()
    selecting_city = State()
    waiting_location_coords = State()
    selecting_mode = State()
    selecting_flags = State()
    waiting_photos = State()
    confirming_submission = State()


@dataclass(slots=True)
class DraftStep:
    message: Message
    state: FSMContext
    service: ListingDraftInteractionService
    actor: Actor
    data: dict[str, object]
    raw_state: str | None
    listing_id: UUID | None = field(init=False)

    def __post_init__(self) -> None:
        self.listing_id = render.read_id(self.data.get("listing_id"))

    async def expired(self) -> None:
        await self.state.clear()
        await ui.reply(
            self.message,
            "Сеанс редактирования истёк. Откройте черновик заново.",
            render.action_button(nav.Action.BACK_TO_DRAFTS),
        )

    async def begin(
        self, step: State, text: str, *buttons: render.Button, **data: object
    ) -> None:
        if self.listing_id is not None:
            data["listing_id"] = self.listing_id.hex
        await self.state.set_data(data)
        await self.state.set_state(step)
        await render.prompt(self.message, text, *buttons, listing_id=self.listing_id)

    async def show(self, view: nav.DraftView) -> None:
        if view.screen not in {nav.Screen.FIELD_CORRECTION, nav.Screen.CITY_RESULTS}:
            await self.state.clear()
        await render.show_draft_view(self.message, view, listing_id=self.listing_id)

    async def update(self, call: DraftUpdate, *args: object, **kwargs: object) -> None:
        key = self.listing_id
        if key is None:
            await self.expired()
            return
        cid = active_correlation_id()
        await self.show(
            await call(self.actor, key, *args, correlation_id=cid, **kwargs)
        )

    async def search(self, query: str | None) -> None:
        view = await self.service.search_cities(
            self.actor, query=query, correlation_id=active_correlation_id()
        )
        if view.screen is nav.Screen.CITY_RESULTS:
            await self.state.set_state(DraftStates.selecting_city)
        await self.show(view)

    async def location(self, point: Location | None = None) -> None:
        city_id = render.read_id(self.data.get("city_id"))
        if city_id is None:
            await self.expired()
            return
        coordinates = {}
        if point is not None:
            if not (isfinite(point.latitude) and isfinite(point.longitude)):
                view = nav.build_field_correction_view(
                    "location", listing_id=self.listing_id
                )
                await self.show(view)
                return
            coordinates = {
                "latitude": f"{point.latitude:.6f}",
                "longitude": f"{point.longitude:.6f}",
            }
        await self.update(self.service.update_location, city_id=city_id, **coordinates)

    async def price(self, value: str, *, choose_period: bool = False) -> None:
        try:
            currency = dto.GatewayCurrency(self.data.get("currency"))
            period = dto.GatewayRentalPeriodUnit(
                value if choose_period else self.data.get("period_unit")
            )
        except ValueError:
            await self.expired()
            return
        if choose_period:
            data = {"currency": currency.value, "period_unit": period.value}
            await self.begin(
                DraftStates.waiting_price_amount, "Введите сумму аренды.", **data
            )
        else:
            price = {"amount": value, "currency": currency, "period_unit": period}
            await self.update(self.service.update_price, **price)

    async def contact(self, key: UUID, value: str) -> None:
        mode = dto.GatewayContactMode
        if value == mode.IN_BOT_ONLY.value:
            prefs = dto.GatewayContactPreferences()
            await self.update(self.service.update_contact_preferences, prefs)
            return
        if value == mode.IN_BOT_AND_DIRECT.value:
            await self.state.update_data(flags=0)
            await self.state.set_state(DraftStates.selecting_flags)
            await render.contact_flags(self.message, 0, key)
            return
        flags = self.data.get("flags")
        if type(flags) is not int or not 0 <= flags <= 7:
            await self.expired()
        elif value == "save" and flags:
            sharing = (bool(flags & bit) for bit in (1, 2, 4))
            prefs = dto.GatewayContactPreferences(mode.IN_BOT_AND_DIRECT, *sharing)
            await self.update(self.service.update_contact_preferences, prefs)
        else:
            if value != "save":
                flags ^= 1 << int(value)
                await self.state.update_data(flags=flags)
            await render.contact_flags(self.message, flags, key)

    async def photos(self, key: UUID, *, save: bool = False) -> None:
        pending = self.data.get("photos")
        if not isinstance(pending, list) or not all(
            isinstance(item, str) for item in pending
        ):
            await self.expired()
            return
        if save and pending:
            await self.update(self.service.update_photos, pending)
            return
        if photos := self.message.photo:
            file_id = photos[-1].file_id
            if len(pending) < 10 and file_id not in pending:
                pending = [*pending, file_id]
                await self.state.update_data(photos=pending)
        await render.photos(self.message, len(pending), key)

    async def choose(self, key: UUID, kind: str, value: str) -> None:
        match kind:
            case "category":
                await self.update(
                    self.service.update_category, dto.GatewayListingCategory(value)
                )
            case "currency":
                await self.begin(
                    DraftStates.selecting_period,
                    "Выберите период аренды.",
                    *render.picker("period"),
                    currency=value,
                )
            case "period":
                await self.price(value, choose_period=True)
            case "city":
                await self.begin(
                    DraftStates.waiting_location_coords,
                    "При желании прикрепите геопозицию через меню вложений Telegram.",
                    render.CITY_ONLY,
                    city_id=value,
                )
            case "catalog":
                await self.search(None)
            case "location":
                await self.location()
            case "photos":
                await self.photos(key, save=True)
            case "mode" | "flag":
                await self.contact(key, value)

"""Ephemeral owner edit state and validation at the FSM boundary."""

from dataclasses import dataclass, field
from secrets import token_hex
from typing import Any, Self
from uuid import UUID

from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup

from telegram_gateway.bot.draft_rendering import read_id
from telegram_gateway.bot.owner_listings_rendering import valid_token
from telegram_gateway.listings import draft_contract as dto
from telegram_gateway.listings.domain.draft_navigation import DraftField


class OwnerEditStates(StatesGroup):
    choosing_field = State()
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


Steps = OwnerEditStates
FIELDS: dict[str, tuple[DraftField, State]] = {
    "title": ("title", Steps.waiting_text),
    "desc": ("description", Steps.waiting_text),
    "terms": ("rental_terms", Steps.waiting_text),
    "cat": ("category", Steps.selecting_category),
    "price": ("price", Steps.selecting_currency),
    "loc": ("location", Steps.waiting_city_query),
    "contact": ("contact_preferences", Steps.selecting_mode),
    "photos": ("photos", Steps.waiting_photos),
}
START_STEPS = dict(FIELDS.values())
_TEXT_FIELDS = tuple(
    field for field, step in FIELDS.values() if step == Steps.waiting_text
)
_CURRENCIES = tuple(item.value for item in dto.GatewayCurrency)
_PERIODS = tuple(item.value for item in dto.GatewayRentalPeriodUnit)


def _valid_data(step: State, data: dict[str, object]) -> bool:
    if step == Steps.waiting_text:
        return data.get("field") in _TEXT_FIELDS
    if step == Steps.waiting_location_coords:
        return read_id(data.get("city_id")) is not None
    if step == Steps.selecting_flags:
        flags = data.get("flags")
        return type(flags) is int and 0 <= flags <= 7
    if step == Steps.waiting_photos:
        photos = data.get("photos")
        return (
            isinstance(photos, list)
            and len(photos) <= 10
            and all(isinstance(item, str) and item for item in photos)
            and len(set(photos)) == len(photos)
        )
    if step in (Steps.selecting_period, Steps.waiting_price_amount):
        period_ok = (
            step == Steps.selecting_period or data.get("period_unit") in _PERIODS
        )
        return data.get("currency") in _CURRENCIES and period_ok
    return True


@dataclass(slots=True)
class EditSession:
    listing_id: UUID
    step: State
    data: dict[str, Any] = field(repr=False)

    @classmethod
    def load(cls, step: State, data: dict[str, Any]) -> Self | None:
        key = read_id(data.get("listing_id"))
        if key and valid_token(data.get("token")) and _valid_data(step, data):
            return cls(key, step, data)
        return None

    async def move(self, state: FSMContext, step: State, **data: object) -> None:
        self.step, self.data = step, {"token": token_hex(8), **data}
        await state.set_data({"listing_id": self.listing_id.hex, **self.data})
        await state.set_state(step)

from aiogram.fsm.state import StatesGroup, State


class AdvertisementState(StatesGroup):
    add_advertisement = State()
    name_advertisement = State()
    description_advertisement = State()
    price_advertisement = State()
    location_advertisement = State()
    photo_advertisement = State()
    confirm_advertisement = State()


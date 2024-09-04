import logging

from aiogram import Router, F
from aiogram.filters import StateFilter, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.types import Message
from aiogram_dialog import Dialog, Window, DialogManager, StartMode
from aiogram_dialog.widgets.kbd import Button
from aiogram_dialog.widgets.text import Const, Format

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from dialogs.getters import get_user_name
from dialogs.states import AdvertisementState

logger = logging.getLogger(__name__)

router = Router(name="start_router")

start_menu_dialog = Dialog(
    Window(
        Format(text="Привет, {name}!\n"),
        Button(Const("Добавить объявление"), id="add_advertisement_btn"),
        getter=get_user_name,
        state=AdvertisementState.add_advertisement
    )
)


@router.message(CommandStart())
async def start_cmd_process(message: Message, session: AsyncSession, dialog_manager: DialogManager):
        await dialog_manager.start(state=AdvertisementState.add_advertisement, mode=StartMode.RESET_STACK)


import logging

from aiogram import Router, F
from aiogram.filters import StateFilter, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.types import Message, ChatMemberLeft, ChatMemberBanned, CallbackQuery, InlineKeyboardButton, \
    InlineKeyboardMarkup
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

router = Router(name="start_router")


@router.message(CommandStart())
async def start_cmd_process(message: Message, session: AsyncSession, state: FSMContext, user):
        await message.answer(text=f"Привет, {message.from_user.full_name}!")
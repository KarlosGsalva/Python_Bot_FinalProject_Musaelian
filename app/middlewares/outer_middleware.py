import logging
from typing import Callable, Awaitable, Dict, Any

from aiogram import BaseMiddleware
from aiogram.types import TelegramObject, Message, CallbackQuery
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from db import User

logger = logging.getLogger(__name__)


class DbSessionMiddleware(BaseMiddleware):
    def __init__(self, session_pool: async_sessionmaker):
        super().__init__()
        self.session_pool = session_pool

    async def __call__(
        self,
        handler: Callable[[TelegramObject, Dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: Dict[str, Any],
    ) -> Any:
        async with self.session_pool() as session:
            message = event.callback_query or event.message

            # Проверка типа события и чата
            if isinstance(message, Message):
                if message.chat.type != "private":
                    logger.debug("Message is not from a private chat. Skipping...")
                    return  # Прекращаем обработку, если сообщение не из личного чата
            elif isinstance(message, CallbackQuery):
                if message.message.chat.type != "private":
                    logger.debug("CallbackQuery is not from a private chat. Skipping...")
                    return  # Прекращаем обработку, если callback-запрос не из личного чата
            else:
                logger.debug("Event does not contain a valid message or callback query. Skipping...")
                return  # Прекращаем обработку, если событие не содержит допустимого сообщения или callback-запроса

            logger.debug("Session created")
            data["session"] = session

            # Попытка найти пользователя в БД
            user = await session.execute(select(User).filter_by(user_id=message.from_user.id))

            data["user"] = user
            return await handler(event, data)

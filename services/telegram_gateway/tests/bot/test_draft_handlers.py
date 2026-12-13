"""Private listing workflows through aiogram and a disposable FSM."""

from __future__ import annotations

from dataclasses import fields, replace
from html import escape
from typing import cast
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
from aiogram import Bot, Dispatcher
from aiogram.enums import ParseMode
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.methods import AnswerCallbackQuery, SendMessage
from aiogram.types import InlineKeyboardMarkup, Update

from telegram_gateway.bot.draft_handlers import create_draft_router
from telegram_gateway.bot.entry_handlers import create_entry_router
from telegram_gateway.bot.settings import GatewayRuntimeSettings
from telegram_gateway.identity.application.entry import EntryInteractionService
from telegram_gateway.identity.contract import (
    GatewayContractError,
    GatewayContractErrorCode,
    GatewayEntryResponse,
    GatewayRegistrationState,
    GatewayTelegramActor,
    GatewayUserSummary,
    IdentityGatewayPort,
)
from telegram_gateway.identity.profile_contract import GATEWAY_UNSET
from telegram_gateway.listings import draft_contract as dto
from telegram_gateway.listings import draft_labels as labels
from telegram_gateway.listings.application.drafts import ListingDraftInteractionService
from telegram_gateway.listings.domain.draft_navigation import DraftAction as Action
from telegram_gateway.logging import bind_correlation_id, reset_correlation_id

pytestmark = pytest.mark.anyio
SETTINGS = GatewayRuntimeSettings.from_env(
    {
        "TELEGRAM_BOT_TOKEN": "42:" + "fake_token_" * 3,
        "GATEWAY_MARKETPLACE_BASE_URL": "http://drafts.test",
        "GATEWAY_MARKETPLACE_SERVICE_TOKEN": "test-service-token",
        "GATEWAY_REDIS_URL": "redis://gateway_fsm:disposable@127.0.0.1/0",
        "GATEWAY_TERMS_VERSION": "t1",
        "GATEWAY_PRIVACY_NOTICE_VERSION": "p1",
    }
)
ACTOR = GatewayTelegramActor(123, "owner")
OWNER = UUID(int=1)
LISTING = UUID(int=12)
FIRST_CITY = dto.City(
    UUID(int=20),
    "RU",
    "Железногорск",
    "Курская область",
    "Железногорск, Курская область <&>",
)
SECOND_CITY = dto.City(
    UUID(int=21),
    "RU",
    "Железногорск",
    "Красноярский край",
    "Железногорск, Красноярский край",
)
TITLE = '<b>"Частная дрель"</b> & чехол'
DESCRIPTION = '<a href="https://invalid.test">Описание инструмента</a>'
TERMS = "<b>Самовывоз</b>"
TRACE = "draft-dispatcher-test"
COORDS = {"latitude": 55.75123349, "longitude": 37.61234591}


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


class Chat:
    drafts: Drafts
    identity: AsyncMock

    def __init__(self) -> None:
        self.session = AsyncMock()
        self.bot = Bot(SETTINGS.bot_token, session=self.session)
        self.dispatcher = Dispatcher(storage=MemoryStorage())
        self.state = self.dispatcher.fsm.get_context(
            bot=self.bot, chat_id=123, user_id=123
        )
        self.sender = {
            "id": 123,
            "first_name": "Владелец",
            "username": "owner",
            "is_bot": False,
        }
        self.chat = {"type": "private", "id": 123}
        self.update_id = 0

    async def feed(self, *, callback: str | None = None, **content: object) -> None:
        self.update_id += 1
        self.session.reset_mock()
        message = {
            "message_id": self.update_id,
            "date": 123,
            "chat": self.chat,
            "from": self.sender,
            **content,
        }
        event = (
            {"message": message}
            if callback is None
            else {
                "callback_query": {
                    "id": "click",
                    "chat_instance": "chat",
                    "from": self.sender,
                    "data": callback,
                    "message": message
                    | {
                        "from": {"id": 42, "first_name": "Bot", "is_bot": True},
                    },
                }
            }
        )
        binding = bind_correlation_id(TRACE)
        try:
            await self.dispatcher.feed_update(
                self.bot, Update.model_validate({"update_id": self.update_id, **event})
            )
        finally:
            reset_correlation_id(binding)

    @property
    def reply(self) -> SendMessage:
        [reply] = [
            call.args[1]
            for call in self.session.await_args_list
            if isinstance(call.args[1], SendMessage)
        ]
        assert reply.parse_mode == ParseMode.HTML
        return reply

    @property
    def buttons(self) -> dict[str, str]:
        markup = self.reply.reply_markup
        assert isinstance(markup, InlineKeyboardMarkup)
        result = {}
        for row in markup.inline_keyboard:
            for button in row:
                token = button.callback_data
                assert token and len(token.encode("ascii")) <= 64
                result[button.text] = token
        return result

    async def click(
        self, *, label: str | None = None, token: str | None = None
    ) -> str | None:
        await self.feed(callback=self.buttons[label] if label is not None else token)
        [answer] = [
            call.args[1]
            for call in self.session.await_args_list
            if isinstance(call.args[1], AnswerCallbackQuery)
        ]
        return answer.text

    async def photo(self, name: str) -> None:
        await self.feed(
            photo=[
                {
                    "file_id": "thumbnail",
                    "file_unique_id": "small",
                    "width": 1,
                    "height": 1,
                },
                {"file_id": name, "file_unique_id": name, "width": 100, "height": 100},
            ]
        )


class Drafts:
    def __init__(self) -> None:
        self.port = AsyncMock(spec=dto.ListingDraftGatewayPort)
        self.port.create_draft.side_effect = self.create
        self.port.get_own_draft.side_effect = self.get
        self.port.list_own_drafts.side_effect = self.list
        self.port.edit_draft.side_effect = self.edit
        self.port.list_cities.return_value = (FIRST_CITY, SECOND_CITY)
        self.saved: dto.Draft | None = None

    def create(
        self, actor: GatewayTelegramActor, request: dto.Create, *, correlation_id: str
    ) -> dto.Draft:
        assert actor == ACTOR and correlation_id == TRACE
        self.saved = dto.Draft(LISTING, OWNER, request.title)
        return self.saved

    def get(
        self, actor: GatewayTelegramActor, key: UUID, *, correlation_id: str
    ) -> dto.Draft:
        assert actor == ACTOR and key == LISTING and correlation_id == TRACE
        assert self.saved is not None
        return self.saved

    def list(
        self, actor: GatewayTelegramActor, *, correlation_id: str
    ) -> tuple[dto.Draft, ...]:
        assert actor == ACTOR and correlation_id == TRACE
        return () if self.saved is None else (self.saved,)

    def edit(
        self,
        actor: GatewayTelegramActor,
        key: UUID,
        request: dto.Edit,
        *,
        correlation_id: str,
    ) -> dto.Draft:
        saved = self.get(actor, key, correlation_id=correlation_id)
        changes = {
            field.name: getattr(request, field.name)
            for field in fields(request)
            if getattr(request, field.name) is not GATEWAY_UNSET
        }
        if isinstance(request.location, dto.GatewayLocationInput):
            changes["location"] = dto.GatewayDraftLocation(
                request.location.city_id, request.location.coordinates is not None
            )
        if (
            request.price
            and isinstance(request.price, dto.GatewayPrice)
            and request.price.amount == "1.123"
        ):
            raise GatewayContractError(GatewayContractErrorCode.VALIDATION_ERROR)
        self.saved = replace(saved, **changes)
        return self.saved


@pytest.fixture
def chat() -> Chat:
    result = Chat()
    result.drafts = Drafts()
    result.identity = AsyncMock(spec=IdentityGatewayPort)
    result.identity.enter.return_value = GatewayEntryResponse(
        GatewayRegistrationState.REGISTERED_CURRENT,
        GatewayUserSummary(OWNER, "Владелец"),
    )
    entry = EntryInteractionService(cast(IdentityGatewayPort, result.identity))
    drafts = ListingDraftInteractionService(
        cast(dto.ListingDraftGatewayPort, result.drafts.port)
    )
    result.dispatcher.include_router(create_draft_router(drafts, entry))
    result.dispatcher.include_router(create_entry_router(entry, SETTINGS))
    return result


async def open_draft(chat: Chat) -> None:
    chat.drafts.saved = dto.Draft(LISTING, OWNER, TITLE)
    await chat.click(token="nav:my_listings")
    assert chat.buttons[TITLE] == f"drf:open:{LISTING.hex}"
    await chat.click(label=TITLE)


async def select_city(chat: Chat, *, search: bool) -> None:
    await chat.click(label=Action.EDIT_LOCATION.value)
    if search:
        await chat.feed(text="Железногорск")
    else:
        await chat.click(label="Показать все города")
    chat.drafts.port.list_cities.assert_awaited_with(
        ACTOR,
        query="Железногорск" if search else None,
        country_code="RU",
        correlation_id=TRACE,
    )
    assert chat.buttons[FIRST_CITY.label] == f"drf:city:{FIRST_CITY.city_id.hex}"
    assert SECOND_CITY.label in chat.buttons
    await chat.click(label=FIRST_CITY.label)


async def test_create_list_open_edit_and_escape(chat: Chat) -> None:
    await chat.click(token="nav:my_listings")
    assert "нет черновиков" in chat.reply.text
    await chat.click(label=Action.CREATE_DRAFT.value)
    await chat.feed(text=TITLE)
    assert escape(TITLE) in chat.reply.text and TITLE not in chat.reply.text
    assert "не указано" in chat.reply.text
    assert "недоступен для публичного просмотра" in chat.reply.text
    assert Action.SUBMIT_FOR_MODERATION.value not in chat.buttons
    assert await chat.state.get_state() is None
    await chat.click(label=Action.BACK_TO_DRAFTS.value)
    assert chat.buttons[TITLE] == f"drf:open:{LISTING.hex}"
    await chat.click(label=TITLE)
    for action, text in (
        (Action.EDIT_TITLE, TITLE + " новый"),
        (Action.EDIT_DESCRIPTION, DESCRIPTION),
        (Action.EDIT_RENTAL_TERMS, TERMS),
    ):
        await chat.click(label=action.value)
        assert text not in str(await chat.state.get_data())
        await chat.feed(text=text)
        assert escape(text) in chat.reply.text and text not in chat.reply.text
        assert await chat.state.get_data() == {}
    await chat.click(label=Action.EDIT_CATEGORY.value)
    assert set(labels.CATEGORY_LABELS.values()) <= chat.buttons.keys()
    await chat.click(label=labels.CATEGORY_LABELS[dto.GatewayListingCategory.TOOLS])
    assert (
        chat.drafts.saved
        and chat.drafts.saved.category is dto.GatewayListingCategory.TOOLS
    )
    assert "Инструменты" in chat.reply.text


async def test_exact_price_recovers_in_place(chat: Chat) -> None:
    await open_draft(chat)
    await chat.click(label=Action.EDIT_PRICE.value)
    assert set(labels.CURRENCY_LABELS.values()) <= chat.buttons.keys()
    await chat.click(label="Рубли")
    assert set(labels.PERIOD_UNIT_LABELS.values()) <= chat.buttons.keys()
    await chat.click(label="День")
    step = await chat.state.get_state()
    data = await chat.state.get_data()
    assert step and step.endswith("waiting_price_amount")
    assert set(data) == {"listing_id", "currency", "period_unit"}
    for invalid in ("NaN", "1.123"):
        await chat.feed(text=invalid)
        assert "Укажите цену" in chat.reply.text
        assert await chat.state.get_state() == step
        assert await chat.state.get_data() == data
    await chat.feed(text="9999999999999999,99")
    assert "9999999999999999.99" in chat.reply.text
    assert "Рубли" in chat.reply.text and "День" in chat.reply.text
    assert await chat.state.get_state() is None
    assert await chat.state.get_data() == {}


async def test_city_only_and_private_coordinates(chat: Chat) -> None:
    await open_draft(chat)
    await select_city(chat, search=True)
    data = await chat.state.get_data()
    assert set(data) == {"listing_id", "city_id"}
    await chat.click(label="Сохранить только город (без координат)")
    assert "город выбран, без координат" in chat.reply.text
    assert chat.drafts.saved and chat.drafts.saved.location == dto.GatewayDraftLocation(
        FIRST_CITY.city_id, False
    )
    await select_city(chat, search=False)
    await chat.feed(location={"latitude": float("inf"), "longitude": 2.0})
    assert await chat.state.get_data() == data
    assert "координаты" in chat.reply.text
    await chat.feed(location=COORDS)
    request = chat.drafts.port.edit_draft.await_args.args[2]
    assert request.location.coordinates == dto.GatewayCoordinates(
        "55.751233", "37.612346"
    )
    assert "город выбран, координаты сохранены" in chat.reply.text
    assert "55.751" not in chat.reply.text and "37.612" not in chat.reply.text
    assert await chat.state.get_data() == {}
    assert await chat.state.get_state() is None


async def test_contact_and_photo_collection(chat: Chat) -> None:
    await open_draft(chat)
    await chat.click(label=Action.EDIT_CONTACT_PREFERENCES.value)
    await chat.click(label="Только через бота")
    assert (
        chat.drafts.saved
        and chat.drafts.saved.contact_preferences == dto.GatewayContactPreferences()
    )
    await chat.click(label=Action.EDIT_CONTACT_PREFERENCES.value)
    await chat.click(label="Через бота и напрямую")
    for caption in ("Telegram", "Телефон", "Электронная почта", "Телефон"):
        label = next(label for label in chat.buttons if caption in label)
        await chat.click(label=label)
    await chat.click(label="Сохранить")
    assert chat.drafts.saved.contact_preferences == dto.GatewayContactPreferences(
        dto.GatewayContactMode.IN_BOT_AND_DIRECT, True, False, True
    )
    await chat.click(label=Action.EDIT_PHOTOS.value)
    for name in ("photo-0", *(f"photo-{index}" for index in range(11))):
        await chat.photo(name)
    assert sorted((await chat.state.get_data())["photos"]) == [
        f"photo-{index}" for index in range(10)
    ]
    assert "10" in chat.reply.text and "photo-" not in chat.reply.text
    await chat.click(label="Сохранить фотографии")
    assert chat.drafts.saved.photos == tuple(f"photo-{index}" for index in range(10))
    assert await chat.state.get_data() == {}


async def test_clear_optional_fields_and_back_to_menu(chat: Chat) -> None:
    chat.drafts.saved = dto.Draft(
        LISTING,
        OWNER,
        TITLE,
        description=DESCRIPTION,
        rental_terms=TERMS,
        category=dto.GatewayListingCategory.TOOLS,
        photos=("photo",),
        price=dto.GatewayPrice(
            "3.00", dto.GatewayCurrency.RUB, dto.GatewayRentalPeriodUnit.DAY
        ),
        location=dto.GatewayDraftLocation(FIRST_CITY.city_id, True),
    )
    await chat.click(token=f"drf:open:{LISTING.hex}")
    for action, field in (
        (Action.CLEAR_DESCRIPTION, "description"),
        (Action.CLEAR_RENTAL_TERMS, "rental_terms"),
        (Action.CLEAR_CATEGORY, "category"),
        (Action.CLEAR_PRICE, "price"),
        (Action.CLEAR_LOCATION, "location"),
        (Action.CLEAR_PHOTOS, "photos"),
    ):
        await chat.click(label=action.value)
        assert getattr(chat.drafts.saved, field) == (() if field == "photos" else None)
        assert action.value not in chat.buttons
    await chat.click(label=Action.BACK_TO_MAIN_MENU.value)
    chat.identity.enter.assert_awaited_once_with(ACTOR, correlation_id=TRACE)
    assert "nav:my_listings" in chat.buttons.values()


async def test_start_cancel_expiry_and_stale_callbacks(chat: Chat) -> None:
    await open_draft(chat)
    await chat.click(label=Action.EDIT_PRICE.value)
    stale = chat.buttons["Рубли"]
    assert await chat.click(token=f"drf:open:{LISTING.hex}") == "Эта кнопка недоступна."
    await chat.click(token=stale)
    step = await chat.state.get_state()
    assert await chat.click(token=stale) == "Эта кнопка недоступна."
    assert await chat.state.get_state() == step
    await chat.feed(text="/start")
    assert await chat.state.get_data() == {}
    assert await chat.state.get_state() is None
    assert "nav:my_listings" in chat.buttons.values()
    await chat.click(token=stale)
    assert "истёк" in chat.reply.text
    assert await chat.state.get_data() == {}
    assert await chat.click(token="drf:open:{invalid}") == "Эта кнопка недоступна."
    await chat.click(token=f"drf:open:{LISTING.hex}")
    await chat.click(label=Action.EDIT_TITLE.value)
    await chat.state.set_data({})
    await chat.feed(text="Expired title")
    assert "истёк" in chat.reply.text
    assert await chat.state.get_state() is None
    chat.drafts.port.edit_draft.assert_not_awaited()
    await chat.click(token=f"drf:open:{LISTING.hex}")
    await chat.click(label=Action.EDIT_PHOTOS.value)
    await chat.photo("unsaved")
    await chat.click(label=Action.BACK_TO_DRAFT.value)
    assert await chat.state.get_data() == {}
    chat.drafts.port.edit_draft.assert_not_awaited()


@pytest.mark.parametrize("context", ["group", "bot"])
async def test_untrusted_callbacks_and_messages_are_ignored(
    chat: Chat, context: str
) -> None:
    await open_draft(chat)
    await chat.click(label=Action.EDIT_TITLE.value)
    if context == "group":
        chat.chat["type"] = "group"
    else:
        chat.sender["is_bot"] = True
    calls = chat.drafts.port.list_own_drafts.await_count
    await chat.feed(callback="nav:my_listings")
    chat.session.assert_not_awaited()
    await chat.feed(text="Unauthorized")
    chat.session.assert_not_awaited()
    assert chat.drafts.port.list_own_drafts.await_count == calls
    chat.drafts.port.edit_draft.assert_not_awaited()

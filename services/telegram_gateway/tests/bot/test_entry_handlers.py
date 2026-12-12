"""Private Telegram updates through the native dispatcher and Identity v1."""

import json
from asyncio import run
from html import escape
from unittest.mock import AsyncMock
from uuid import UUID

import httpx
import pytest
from aiogram import Bot, Dispatcher
from aiogram.enums import ParseMode
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.methods import AnswerCallbackQuery, SendMessage
from aiogram.types import InlineKeyboardMarkup, Update

from telegram_gateway.bot.entry_handlers import RegistrationStates, create_entry_router
from telegram_gateway.bot.settings import GatewayRuntimeSettings
from telegram_gateway.identity.application.entry import EntryInteractionService
from telegram_gateway.identity.contract import (
    GatewayAdminPermission as Permission,
)
from telegram_gateway.identity.contract import (
    GatewayEntryResponse,
    GatewayRegistrationRequest,
    GatewayTelegramActor,
    GatewayUserSummary,
    IdentityGatewayPort,
)
from telegram_gateway.identity.contract import (
    GatewayRegistrationState as Status,
)
from telegram_gateway.identity.infrastructure.http_client import (
    HttpIdentityGatewayClient,
)

INJECTION = '<b>Официально</b> <a href="http://evil">click</a>'
SETTINGS = GatewayRuntimeSettings.from_env(
    {
        "TELEGRAM_BOT_TOKEN": "42:" + "a" * 24,
        "GATEWAY_MARKETPLACE_BASE_URL": "http://identity.test",
        "GATEWAY_MARKETPLACE_SERVICE_TOKEN": "test-service-token",
        "GATEWAY_REDIS_URL": "redis://gateway_fsm:disposable@127.0.0.1:6380/0",
        "GATEWAY_TERMS_VERSION": 't<&"',
        "GATEWAY_PRIVACY_NOTICE_VERSION": "p<&'",
    }
)
ACTOR = GatewayTelegramActor(123, "visitor")
VISITOR = GatewayEntryResponse(Status.UNREGISTERED, None)
LEGAL = GatewayEntryResponse(Status.REGISTERED_REQUIRES_LEGAL_RECORDS, None)
MANAGE = "nav:admin_manage_moderators"


def current(*permissions: Permission) -> GatewayEntryResponse:
    return GatewayEntryResponse(
        Status.REGISTERED_CURRENT,
        GatewayUserSummary(
            UUID(int=1),
            INJECTION,
            permissions=frozenset(permissions),
            is_super_moderator=Permission.MANAGE_MODERATORS in permissions,
        ),
    )


class FakeIdentity:
    def __init__(self) -> None:
        self.response = VISITOR
        self.entries: list[GatewayTelegramActor] = []
        self.requests: list[GatewayRegistrationRequest] = []

    async def enter(
        self, actor: GatewayTelegramActor, *, correlation_id: str | None = None
    ) -> GatewayEntryResponse:
        self.entries.append(actor)
        return self.response

    async def register(
        self,
        actor: GatewayTelegramActor,
        request: GatewayRegistrationRequest,
        *,
        correlation_id: str | None = None,
    ) -> GatewayUserSummary:
        assert actor == ACTOR
        self.requests.append(request)
        return GatewayUserSummary(UUID(int=1), request.display_name)


class Chat:
    def __init__(self, port: IdentityGatewayPort) -> None:
        self.session = AsyncMock()
        self.bot = Bot(SETTINGS.bot_token, session=self.session)
        self.dispatcher = Dispatcher(storage=MemoryStorage())
        self.dispatcher.include_router(
            create_entry_router(EntryInteractionService(port), SETTINGS)
        )
        self.state = self.dispatcher.fsm.get_context(
            bot=self.bot, chat_id=123, user_id=123
        )
        self.sender = {
            "id": 123,
            "first_name": INJECTION,
            "username": "visitor",
            "is_bot": False,
        }
        self.chat_type = "private"

    async def feed(
        self, text: str | None = None, *, callback: str | None = None
    ) -> None:
        self.session.reset_mock()
        message = {
            "message_id": 1,
            "date": 123,
            "chat": {"type": self.chat_type, "id": 123},
            "from": self.sender,
            "text": text,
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
                    | {"from": {"id": 42, "first_name": "Bot", "is_bot": True}},
                }
            }
        )
        await self.dispatcher.feed_update(
            self.bot, Update.model_validate({"update_id": 1, **event})
        )

    async def click(self, token: str) -> AnswerCallbackQuery:
        await self.feed(callback=token)
        answers = [
            call.args[1]
            for call in self.session.await_args_list
            if isinstance(call.args[1], AnswerCallbackQuery)
        ]
        assert len(answers) == 1 and answers[0].callback_query_id == "click"
        return answers[0]

    @property
    def reply(self) -> SendMessage:
        [reply] = [
            call.args[1]
            for call in self.session.await_args_list
            if isinstance(call.args[1], SendMessage)
        ]
        assert reply.parse_mode == ParseMode.HTML
        assert INJECTION not in reply.text
        return reply

    @property
    def buttons(self) -> set[str]:
        markup = self.reply.reply_markup
        assert isinstance(markup, InlineKeyboardMarkup)
        tokens = set()
        for row in markup.inline_keyboard:
            for button in row:
                token = button.callback_data
                assert token and token.startswith(("nav:", "reg:"))
                assert len(token.encode("ascii")) <= 64
                assert any("А" <= char <= "я" for char in button.text)
                tokens.add(token)
        return tokens

    async def begin(self) -> None:
        await self.feed("/start listing_1")
        await self.click("nav:start_registration")
        assert (
            await self.state.get_state()
            == RegistrationStates.waiting_display_name.state
        )


@pytest.mark.parametrize(
    ("payload", "link"),
    [("item_1-", "item_1-"), ("<bad>", None), ("a" * 65, None), ("123 admin", None)],
)
def test_start_resets_and_sanitizes(payload: str, link: str | None) -> None:
    async def exercise() -> None:
        port = FakeIdentity()
        chat = Chat(port)
        await chat.begin()
        await chat.feed(f"/start {payload}")
        assert port.entries == [ACTOR] * 3
        assert await chat.state.get_state() is None
        assert await chat.state.get_data() == (
            {"pending_deep_link": link} if link else {}
        )
        assert chat.buttons == {
            "nav:start_registration",
            "nav:view_help",
            "nav:view_terms",
            "nav:view_privacy",
        }
        assert "регистрации" in chat.reply.text and "<bad>" not in chat.reply.text

    run(exercise())


def test_returning_menus_and_live_revocation() -> None:
    async def exercise() -> None:
        port = FakeIdentity()
        chat = Chat(port)
        port.response = current()
        await chat.feed("/start")
        ordinary = {
            "nav:search",
            "nav:my_listings",
            "nav:my_inquiries",
            "nav:my_rentals",
            "nav:my_profile",
            "nav:view_help",
        }
        assert chat.buttons == ordinary
        assert escape(INJECTION) in chat.reply.text
        port.response = current(Permission.MODERATE_LISTINGS)
        await chat.feed("/start")
        assert chat.buttons == ordinary | {"nav:admin_moderate_listings"}
        port.response = current(*Permission)
        await chat.feed("/start")
        assert MANAGE in chat.buttons and len(chat.buttons) == len(ordinary) + len(
            Permission
        )
        await chat.click(MANAGE)
        assert "не подключ" in chat.reply.text
        port.response = current()
        await chat.click(MANAGE)
        assert "У вас нет доступа к этому действию." in chat.reply.text
        assert chat.buttons == ordinary
        await chat.click("nav:start_registration")
        assert chat.buttons == ordinary
        assert await chat.state.get_state() is None
        assert await chat.state.get_data() == {}
        port.response = LEGAL
        for token in (None, "nav:search", MANAGE, "nav:update_legal"):
            if token:
                await chat.click(token)
            else:
                await chat.feed("/start")
            assert "обновлённые" in chat.reply.text
            assert chat.buttons == {
                "nav:update_legal",
                "nav:view_terms",
                "nav:view_privacy",
                "nav:view_help",
            }
        port.response = VISITOR
        await chat.click("nav:my_profile")
        assert "nav:start_registration" in chat.buttons
        assert port.entries == [ACTOR] * 11

    run(exercise())


@pytest.mark.parametrize("suggested", [True, False])
def test_separate_legal_steps_and_trusted_name(suggested: bool) -> None:
    async def exercise() -> None:
        port = FakeIdentity()
        chat = Chat(port)
        await chat.begin()
        assert chat.buttons == {"reg:use_suggested", "reg:cancel"}
        assert escape(INJECTION) in chat.reply.text
        assert await chat.state.get_data() == {
            "pending_deep_link": "listing_1",
            "suggested_name": INJECTION,
        }
        name = INJECTION if suggested else INJECTION + " 777"
        if suggested:
            await chat.click("reg:use_suggested")
        else:
            await chat.feed(f"  {name}  ")
        assert chat.buttons == {"reg:accept_terms", "reg:cancel"}
        assert (
            escape(name) in chat.reply.text
            and escape(SETTINGS.terms_version) in chat.reply.text
        )
        assert (
            await chat.state.get_state()
            == RegistrationStates.waiting_terms_acceptance.state
        )
        before = await chat.state.get_data()
        assert before["display_name"] == name and "accepted_terms_version" not in before
        for token in (
            "reg:ack_privacy",
            "reg:accept_terms:forged",
            "nav:search:777",
            "reg:use_suggested",
            "🙈",
        ):
            answer = await chat.click(token)
            assert answer.text and "недоступна" in answer.text
            assert await chat.state.get_data() == before
            assert (
                await chat.state.get_state()
                == RegistrationStates.waiting_terms_acceptance.state
            )
            assert not port.requests
        await chat.click("reg:accept_terms")
        assert chat.buttons == {"reg:ack_privacy", "reg:cancel"}
        assert escape(SETTINGS.privacy_notice_version) in chat.reply.text
        assert "администрац" in chat.reply.text and "по умолчанию" in chat.reply.text
        assert await chat.state.get_data() == {
            "pending_deep_link": "listing_1",
            "display_name": name,
            "accepted_terms_version": SETTINGS.terms_version,
        }
        assert (
            await chat.state.get_state()
            == RegistrationStates.waiting_privacy_acknowledgment.state
        )
        assert not port.requests
        await chat.click("reg:ack_privacy")
        assert (
            "Регистрация завершена" in chat.reply.text
            and "listing_1" in chat.reply.text
        )
        assert "nav:search" in chat.buttons
        assert (
            await chat.state.get_data() == {} and await chat.state.get_state() is None
        )
        await chat.click("reg:ack_privacy")
        assert "/start" in chat.reply.text
        assert port.requests == [
            GatewayRegistrationRequest(
                name, SETTINGS.terms_version, SETTINGS.privacy_notice_version
            )
        ]

    run(exercise())


def test_invalid_names_information_cancel_and_retry() -> None:
    async def exercise() -> None:
        port = FakeIdentity()
        chat = Chat(port)
        chat.sender["first_name"] = "x" * 101
        await chat.begin()
        assert chat.buttons == {"reg:cancel"}
        for name in (None, "  ", "\nимя", "a\x00b", "a\u2029b", "z" * 101):
            await chat.feed(name)
            assert "имя" in chat.reply.text and "100" in chat.reply.text
            assert (
                await chat.state.get_state()
                == RegistrationStates.waiting_display_name.state
            )
        for token, label in (
            ("nav:view_terms", escape(SETTINGS.terms_version)),
            ("nav:view_privacy", escape(SETTINGS.privacy_notice_version)),
            ("nav:view_help", "/start"),
        ):
            await chat.click(token)
            assert label in chat.reply.text
            assert await chat.state.get_data() == {"pending_deep_link": "listing_1"}
        await chat.feed("x" * 100)
        assert "reg:accept_terms" in chat.buttons
        await chat.click("reg:cancel")
        assert "отменена" in chat.reply.text and chat.buttons == {"nav:retry_entry"}
        assert (
            await chat.state.get_data() == {} and await chat.state.get_state() is None
        )
        await chat.begin()
        port.response = current()
        await chat.click("nav:retry_entry")
        assert "nav:search" in chat.buttons
        assert (
            await chat.state.get_data() == {} and await chat.state.get_state() is None
        )
        assert not port.requests

    run(exercise())


def test_invalid_senders_and_group_are_ignored() -> None:
    async def exercise() -> None:
        port = FakeIdentity()
        for changes in (
            {"is_bot": True},
            {"id": 0},
            {"id": 2**63},
            {"id": -5},
            {"username": "x\ny"},
            {},
        ):
            chat = Chat(port)
            if changes:
                chat.sender.update(changes)
            else:
                chat.chat_type = "group"
            await chat.feed("/start")
            chat.session.assert_not_called()
            await chat.feed(callback="nav:search")
            chat.session.assert_not_called()
        assert not port.entries

    run(exercise())


@pytest.mark.parametrize("loss", ["state", "data", "both", "stale_terms"])
def test_expired_registration(loss: str) -> None:
    async def exercise() -> None:
        port = FakeIdentity()
        chat = Chat(port)
        await chat.begin()
        await chat.feed("А")
        await chat.click("reg:accept_terms")
        if loss in ("state", "both"):
            await chat.state.set_state(None)
        if loss in ("data", "both"):
            await chat.state.set_data({})
        if loss == "stale_terms":
            await chat.state.update_data(accepted_terms_version="old")
        await chat.click("reg:ack_privacy")
        assert not port.requests
        assert "/start" in chat.reply.text
        assert (
            await chat.state.get_state() is None and await chat.state.get_data() == {}
        )

    run(exercise())


@pytest.mark.parametrize(
    ("status", "code", "text"),
    [
        (429, "RATE_LIMITED", "Слишком много попыток"),
        (503, "UNAVAILABLE", "недоступен"),
        (403, "LEGAL_RECORDS_REQUIRED", "актуальными документами"),
        (409, "DUPLICATE_REGISTRATION", "уже зарегистрированы"),
        (422, "VALIDATION_ERROR", "Введите имя"),
        (0, "timeout", "недоступен"),
    ],
)
def test_gateway_failures(status: int, code: str, text: str) -> None:
    submitted = False

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal submitted
        assert request.headers["X-Actor-Telegram-User-Id"] == "123"
        assert request.headers["X-Actor-Telegram-Username"] == "visitor"
        if not submitted and request.url.path.endswith("/enter"):
            return httpx.Response(200, json={"state": "UNREGISTERED", "user": None})
        if not submitted:
            assert request.url.path.endswith("/register")
            assert json.loads(request.content) == {
                "display_name": "Имя",
                "accepted_terms_version": SETTINGS.terms_version,
                "acknowledged_privacy_notice_version": SETTINGS.privacy_notice_version,
            }
            submitted = True
        if not status:
            raise httpx.ReadTimeout("sensitive")
        return httpx.Response(
            status,
            json={
                "error": {
                    "code": code,
                    "message": "sensitive",
                    "correlation_id": "trace-secret",
                }
            },
        )

    async def exercise() -> None:
        async with HttpIdentityGatewayClient(
            SETTINGS.marketplace, transport=httpx.MockTransport(respond)
        ) as client:
            chat = Chat(client)
            await chat.begin()
            await chat.feed("Имя")
            await chat.click("reg:accept_terms")
            for token in ("reg:ack_privacy", MANAGE):
                await chat.click(token)
                assert submitted and text in chat.reply.text
                assert chat.buttons == {"nav:retry_entry", "nav:view_help"}
                for value in (
                    "sensitive",
                    "trace-secret",
                    code,
                    SETTINGS.bot_token,
                    SETTINGS.marketplace.service_token,
                ):
                    assert value not in chat.reply.text
                assert (
                    await chat.state.get_state() is None
                    and await chat.state.get_data() == {}
                )

    run(exercise())


def test_start_without_sender_is_ignored_before_dispatch() -> None:
    async def exercise() -> None:
        port = FakeIdentity()
        chat = Chat(port)
        update = Update.model_validate(
            {
                "update_id": 1,
                "message": {
                    "message_id": 1,
                    "date": 123,
                    "chat": {"type": "private", "id": 123},
                    "text": "/start",
                },
            }
        )
        await chat.dispatcher.feed_update(chat.bot, update)
        assert not port.entries
        chat.session.assert_not_called()
        chat.chat_type = "group"
        await chat.feed("/start@another_bot")
        chat.session.assert_not_called()

    run(exercise())


def test_untrusted_registration_actions_and_missing_terms_data() -> None:
    async def exercise() -> None:
        port = FakeIdentity()
        chat = Chat(port)
        await chat.begin()
        for token in (
            "reg:accept_terms",
            "reg:ack_privacy",
            "nav:admin_manage_moderators:1",
        ):
            answer = await chat.click(token)
            assert answer.text and "недоступна" in answer.text
        assert port.entries == [ACTOR, ACTOR]
        await chat.feed("Лена")
        await chat.state.set_data({})
        await chat.click("reg:accept_terms")
        assert "/start" in chat.reply.text and not port.requests
        assert await chat.state.get_state() is None
        assert await chat.state.get_data() == {}

    run(exercise())

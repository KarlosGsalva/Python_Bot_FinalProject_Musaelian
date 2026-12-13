"""Moderator administration through the native Gateway dispatcher and HTTP clients."""

import json
from collections.abc import AsyncIterator
from dataclasses import replace
from html import escape
from io import StringIO
from unittest.mock import AsyncMock, patch
from uuid import UUID

import httpx
import pytest
from aiogram import Bot
from aiogram.enums import ParseMode
from aiogram.fsm.state import State
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.methods import AnswerCallbackQuery, SendMessage
from aiogram.types import InlineKeyboardMarkup, Update

from telegram_gateway.bot.app import create_gateway_runtime
from telegram_gateway.bot.moderator_handlers import ModeratorAdminStates
from telegram_gateway.bot.settings import GatewayRuntimeSettings
from telegram_gateway.identity.domain.moderator_navigation import build_admin_menu_view
from telegram_gateway.identity.infrastructure.http_client import (
    HttpIdentityGatewayClient,
)
from telegram_gateway.identity.infrastructure.moderator_client import (
    HttpModeratorAdminGatewayClient,
)
from telegram_gateway.logging import configure_gateway_logging

pytestmark = pytest.mark.anyio
SETTINGS = GatewayRuntimeSettings.from_env(
    {
        "TELEGRAM_BOT_TOKEN": "42:" + "fake_token_" * 3,
        "GATEWAY_MARKETPLACE_BASE_URL": "http://moderator.test",
        "GATEWAY_MARKETPLACE_SERVICE_TOKEN": "fake-moderator-token",
        "GATEWAY_REDIS_URL": "redis://gateway_fsm:fake-password@127.0.0.1/0",
        "GATEWAY_TERMS_VERSION": "t1",
        "GATEWAY_PRIVACY_NOTICE_VERSION": "p1",
    }
)
ADMIN = "nav:admin_manage_moderators"
MENU = {"mod:start_grant", "mod:start_revoke", "mod:back_main"}
TARGET = "a0c69596-ba98-4694-9dc8-101be7611c10"
NAME = '<b>"Имя" & фамилия</b>'
REASON = 'Аудит <script>&"'
PERMISSION_BUTTONS = {
    "mod:perm:listings",
    "mod:perm:reviews",
    "mod:perm:disputes",
    "mod:perm:safety",
    "mod:perm:feedback",
}


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


class Chat:
    def __init__(self) -> None:
        self.http = AsyncMock(side_effect=self.respond)
        self.session = AsyncMock()
        self.permissions = ["MANAGE_MODERATORS"]
        self.status = 200
        self.changed = True
        self.chat_type = "private"
        self.sender = {
            "id": 123,
            "first_name": NAME,
            "username": "operator",
            "is_bot": False,
        }
        bot = Bot(SETTINGS.bot_token, session=self.session)
        transport = httpx.MockTransport(self.http)
        with patch(
            "telegram_gateway.bot.app.create_fsm_storage", return_value=MemoryStorage()
        ):
            self.runtime = create_gateway_runtime(
                SETTINGS,
                bot=bot,
                identity_client=HttpIdentityGatewayClient(
                    SETTINGS.marketplace, transport=transport
                ),
                moderator_client=HttpModeratorAdminGatewayClient(
                    SETTINGS.marketplace, transport=transport
                ),
            )
        self.state = self.runtime.dispatcher.fsm.get_context(
            bot=bot, chat_id=123, user_id=123
        )

    def respond(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/enter"):
            return httpx.Response(
                200,
                json={
                    "state": "REGISTERED_CURRENT",
                    "user": {
                        "user_id": str(UUID(int=1)),
                        "display_name": NAME,
                        "telegram_username": "operator",
                        "is_super_moderator": "MANAGE_MODERATORS" in self.permissions,
                        "permissions": self.permissions,
                    },
                },
            )
        if self.status != 200:
            return httpx.Response(
                self.status,
                json={
                    "error": {
                        "code": "FORBIDDEN" if self.status == 403 else "UNRECOGNIZED",
                        "message": f"{request.url} {REASON} {SETTINGS.marketplace.service_token}",
                    }
                },
            )
        names = json.loads(request.content)["permissions"]
        revoke = request.url.path.endswith("/revocations")
        return httpx.Response(
            200,
            json={
                "target_user_id": TARGET,
                "role": "NONE" if revoke else "MODERATOR",
                "is_super_moderator": False,
                "permissions": [] if revoke else names,
                "changed": self.changed,
                "changed_permissions": names if self.changed else [],
            },
        )

    async def feed(self, token: str | None = None, *, text: str | None = None) -> None:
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
            if token is None
            else {
                "callback_query": {
                    "id": "click",
                    "chat_instance": "chat",
                    "from": self.sender,
                    "data": token,
                    "message": message
                    | {
                        "from": {"id": 42, "first_name": "Bot", "is_bot": True},
                    },
                },
            }
        )
        await self.runtime.dispatcher.feed_update(
            self.runtime.bot, Update.model_validate({"update_id": 1, **event})
        )

    @property
    def reply(self) -> SendMessage:
        [reply] = [
            c.args[1]
            for c in self.session.await_args_list
            if isinstance(c.args[1], SendMessage)
        ]
        assert reply.parse_mode == ParseMode.HTML
        return reply

    @property
    def answer(self) -> AnswerCallbackQuery:
        [answer] = [
            c.args[1]
            for c in self.session.await_args_list
            if isinstance(c.args[1], AnswerCallbackQuery)
        ]
        return answer

    @property
    def buttons(self) -> dict[str, str]:
        markup = self.reply.reply_markup
        assert isinstance(markup, InlineKeyboardMarkup)
        buttons = {}
        for button in (button for row in markup.inline_keyboard for button in row):
            token = button.callback_data
            assert token and len(token.encode("ascii")) <= 64
            assert token not in buttons and any("А" <= c <= "я" for c in button.text)
            buttons[token] = button.text
        return buttons

    @property
    def mutations(self) -> list[httpx.Request]:
        return [
            c.args[0]
            for c in self.http.await_args_list
            if "/moderators/" in c.args[0].url.path
        ]

    async def prepare(self, action: str = "grant") -> None:
        await self.feed(f"mod:start_{action}")
        await self.feed(text=TARGET)
        await self.feed("mod:perm:listings")
        await self.feed("mod:perms_done")
        await self.feed(text=REASON)
        assert (
            await self.state.get_state() == ModeratorAdminStates.confirming_change.state
        )


@pytest.fixture
async def chat() -> AsyncIterator[Chat]:
    chat = Chat()
    try:
        yield chat
    finally:
        await chat.runtime.aclose()


@pytest.mark.parametrize(
    ("action", "changed", "suffix"),
    [
        ("grant", True, "grants"),
        ("grant", False, "grants"),
        ("revoke", True, "revocations"),
        ("revoke", False, "revocations"),
    ],
)
async def test_validated_confirmed_admin_flow(
    chat: Chat, action: str, changed: bool, suffix: str
) -> None:
    chat.changed = changed
    await chat.feed(ADMIN)
    assert set(chat.buttons) == MENU
    await chat.feed(f"mod:start_{action}")
    assert await chat.state.get_data() == {"action": action.upper()}
    await chat.feed(text="123456")
    assert "корректный" in chat.reply.text
    assert (
        await chat.state.get_state()
        == ModeratorAdminStates.waiting_target_user_id.state
    )
    await chat.feed(text=TARGET.upper())
    assert (
        await chat.state.get_state() == ModeratorAdminStates.selecting_permissions.state
    )
    assert set(chat.buttons) == PERMISSION_BUTTONS | {"mod:perms_done", "mod:cancel"}
    unselected = chat.buttons["mod:perm:listings"]
    await chat.feed("mod:perms_done")
    assert "хотя бы одно" in chat.reply.text
    for token in ("listings", "reviews", "reviews", "disputes"):
        await chat.feed("mod:perm:" + token)
    assert chat.buttons["mod:perm:listings"] != unselected
    assert await chat.state.get_value("permissions") == [
        "MODERATE_LISTINGS",
        "RESOLVE_DISPUTES",
    ]
    await chat.feed("mod:perms_done")
    assert "500" in chat.reply.text
    await chat.feed(text="a" * 501)
    assert await chat.state.get_state() == ModeratorAdminStates.waiting_reason.state
    assert "500" in chat.reply.text
    await chat.feed(text=f" {REASON} ")
    assert TARGET in chat.reply.text
    assert REASON not in chat.reply.text
    assert set(chat.buttons) == {"mod:confirm", "mod:cancel"}
    assert await chat.state.get_data() == {
        "action": action.upper(),
        "target_user_id": TARGET,
        "reason": REASON,
        "permissions": ["MODERATE_LISTINGS", "RESOLVE_DISPUTES"],
    }
    assert not chat.mutations
    await chat.feed("mod:confirm")
    [request] = chat.mutations
    assert request.method == "POST"
    assert request.url.path == f"/api/v1/identity/moderators/{TARGET}/{suffix}"
    assert json.loads(request.content) == {
        "permissions": ["MODERATE_LISTINGS", "RESOLVE_DISPUTES"],
        "reason": REASON,
    }
    assert (
        "права обновлены" if changed else "права не изменились"
    ) in chat.reply.text.lower().replace("права модератора", "права")
    assert set(chat.buttons) == MENU
    assert await chat.state.get_data() == {}
    assert await chat.state.get_state() is None
    await chat.feed("mod:confirm")
    assert chat.answer.text == "Эта кнопка недоступна."
    assert len(chat.mutations) == 1


@pytest.mark.parametrize("permissions", [[], ["MODERATE_LISTINGS"]])
async def test_forged_and_stale_menu_callbacks_recheck_permissions(
    chat: Chat, permissions: list[str]
) -> None:
    await chat.feed(ADMIN)
    assert set(chat.buttons) == MENU
    chat.permissions = permissions
    for token in (ADMIN, "mod:start_grant", "mod:start_revoke", "mod:retry"):
        chat.http.reset_mock()
        await chat.feed(token)
        assert "нет доступа" in chat.reply.text.lower()
        assert set(chat.buttons) == {"mod:retry", "mod:back_main"}
        assert await chat.state.get_state() is None
        assert await chat.state.get_data() == {}
        [attempt] = chat.http.await_args_list
        assert attempt.args[0].url.path == "/api/v1/identity/enter"
        assert not chat.mutations


@pytest.mark.parametrize(
    ("status", "text"),
    [
        (403, "нет доступа"),
        (404, "не найден"),
        (409, "одновременно"),
        (503, "недоступен"),
    ],
)
async def test_marketplace_failure_and_correlated_sanitized_logs(
    chat: Chat, status: int, text: str
) -> None:
    await chat.prepare()
    chat.status = status
    stream = StringIO()
    logger = configure_gateway_logging(stream=stream)
    try:
        await chat.feed("mod:confirm")
    finally:
        logger.removeHandler(
            next(h for h in logger.handlers if h.name == "telegram_gateway.operational")
        )
    assert text in chat.reply.text.lower()
    assert await chat.state.get_state() is None
    assert await chat.state.get_data() == {}
    [request] = chat.mutations
    trace = request.headers["X-Correlation-Id"]
    logs = stream.getvalue()
    assert f"correlation_id={trace} operation=grant_permissions error_code=" in logs
    assert f"correlation_id={trace} update_type=callback_query status=handled" in logs
    for secret in (
        TARGET,
        REASON,
        SETTINGS.bot_token,
        SETTINGS.marketplace.service_token,
        SETTINGS.marketplace.base_url,
    ):
        assert secret not in logs


@pytest.mark.parametrize(
    "state",
    [
        ModeratorAdminStates.waiting_target_user_id,
        ModeratorAdminStates.waiting_reason,
        ModeratorAdminStates.confirming_change,
    ],
)
async def test_start_exits_flow_and_renders_fresh_escaped_entry(
    chat: Chat, state: State
) -> None:
    await chat.state.set_state(state)
    await chat.state.set_data({"action": "GRANT"})
    await chat.feed(text="/start")
    assert escape(NAME) in chat.reply.text and NAME not in chat.reply.text
    assert set(chat.buttons) >= {ADMIN}
    assert await chat.state.get_state() is None and await chat.state.get_data() == {}
    assert not chat.mutations


async def test_cancel_back_and_expired_draft(chat: Chat) -> None:
    await chat.prepare()
    await chat.state.set_data({})
    await chat.feed("mod:confirm")
    assert "истёк" in chat.reply.text
    assert await chat.state.get_state() is None and not chat.mutations
    await chat.feed("mod:start_revoke")
    await chat.feed("mod:cancel")
    assert set(chat.buttons) == MENU
    assert await chat.state.get_state() is None
    await chat.feed("mod:back_main")
    assert ADMIN in chat.buttons
    assert escape(NAME) in chat.reply.text


async def test_tampered_and_out_of_order_callbacks_leave_draft_untouched(
    chat: Chat,
) -> None:
    await chat.feed("mod:start_grant")
    chat.http.reset_mock()
    for token in ("mod:confirm", "mod:perms_done", "mod:perm:listings", "mod:tampered"):
        await chat.feed(token)
        assert chat.answer.text == "Эта кнопка недоступна."
        assert chat.session.await_count == 1
        assert (
            await chat.state.get_state()
            == ModeratorAdminStates.waiting_target_user_id.state
        )
        assert await chat.state.get_data() == {"action": "GRANT"}
    await chat.feed(text=TARGET)
    for token in (
        "mod:perm:MANAGE_MODERATORS",
        "mod:perm:PERFORM_DISPUTE_FALLBACK",
        "mod:transfer",
    ):
        await chat.feed(token)
        assert chat.answer.text == "Эта кнопка недоступна."
        assert await chat.state.get_value("permissions") == []
    chat.http.assert_not_awaited()


@pytest.mark.parametrize(("chat_type", "is_bot"), [("group", False), ("private", True)])
async def test_untrusted_telegram_events_are_ignored(
    chat: Chat, chat_type: str, is_bot: bool
) -> None:
    await chat.feed("mod:start_grant")
    chat.http.reset_mock()
    chat.chat_type = chat_type
    chat.sender["is_bot"] = is_bot
    for token in ADMIN, "mod:start_revoke", "mod:confirm":
        await chat.feed(token)
        chat.session.assert_not_awaited()
    for text in (TARGET, "/start@another_bot"):
        await chat.feed(text=text)
        chat.session.assert_not_awaited()
    chat.http.assert_not_awaited()
    assert (
        await chat.state.get_state()
        == ModeratorAdminStates.waiting_target_user_id.state
    )
    assert await chat.state.get_data() == {"action": "GRANT"}


async def test_moderator_view_escapes_dynamic_html(chat: Chat) -> None:
    view = replace(build_admin_menu_view(), message=NAME)
    with patch.object(chat.runtime.moderator_service, "open_menu", return_value=view):
        await chat.feed(ADMIN)
    assert chat.reply.text == escape(NAME, quote=True)
    assert set(chat.buttons) == MENU

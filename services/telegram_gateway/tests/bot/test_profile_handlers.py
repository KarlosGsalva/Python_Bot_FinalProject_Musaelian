"""Profile and consent updates through the Gateway dispatcher and HTTP adapters."""

import json
import logging
from collections.abc import AsyncIterator
from html import escape
from io import StringIO
from unittest.mock import AsyncMock, patch
from uuid import UUID

import httpx
import pytest
from aiogram import Bot
from aiogram.enums import ParseMode
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.methods import AnswerCallbackQuery, SendMessage
from aiogram.types import InlineKeyboardMarkup, Update

from telegram_gateway.bot.app import create_gateway_runtime
from telegram_gateway.bot.settings import GatewayRuntimeSettings
from telegram_gateway.identity.infrastructure.http_client import (
    HttpIdentityGatewayClient,
)
from telegram_gateway.identity.infrastructure.profile_client import (
    HttpProfileGatewayClient,
)
from telegram_gateway.logging import configure_gateway_logging

pytestmark = pytest.mark.anyio
SETTINGS = GatewayRuntimeSettings.from_env(
    {
        "TELEGRAM_BOT_TOKEN": "42:" + "fake_token_" * 3,
        "GATEWAY_MARKETPLACE_BASE_URL": "http://identity.test",
        "GATEWAY_MARKETPLACE_SERVICE_TOKEN": "fake-service-token",
        "GATEWAY_REDIS_URL": "redis://gateway_fsm:fake-password@127.0.0.1/0",
        "GATEWAY_TERMS_VERSION": 't<&"',
        "GATEWAY_PRIVACY_NOTICE_VERSION": "p<&'",
        "GATEWAY_DISCLOSURE_CONSENT_VERSION": 'd2<&"',
    }
)
ME = "/api/v1/identity/me"
NAME = '<b>"Имя" & фамилия</b>'
PHONE = "+12025550123"
EMAIL = "A<&'@example.test"
TERMS = "accepted_terms_version"
PRIVACY = "acknowledged_privacy_notice_version"
LEGAL: dict[str, str] = {
    TERMS: SETTINGS.terms_version,
    PRIVACY: SETTINGS.privacy_notice_version,
}
USER = {
    "user_id": str(UUID(int=1)),
    "display_name": NAME,
    "telegram_username": "visitor",
}
PROFILE: dict[str, object] = {
    **USER,
    **LEGAL,
    "registration_state": "REGISTERED_CURRENT",
    "phone": None,
    "email": None,
    "direct_contact_disclosure": None,
}
ENTRY: dict[str, object] = {
    "state": "REGISTERED_CURRENT",
    "user": {**USER, "permissions": [], "is_super_moderator": False},
}
OVERVIEW = {
    "prof:edit_name",
    "prof:set_phone",
    "prof:set_email",
    "prof:grant_disclosure",
    "prof:withdraw_legal",
    "prof:back_main",
}
RENEW = {"prof:view_terms", "prof:view_privacy", "prof:renew_legal"}


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


class Chat:
    def __init__(self) -> None:
        self.http = AsyncMock()
        self.session = AsyncMock()
        transport = httpx.MockTransport(self.http)
        bot = Bot(SETTINGS.bot_token, session=self.session)
        with patch(
            "telegram_gateway.bot.app.create_fsm_storage", return_value=MemoryStorage()
        ):
            self.runtime = create_gateway_runtime(
                SETTINGS,
                bot=bot,
                identity_client=HttpIdentityGatewayClient(
                    SETTINGS.marketplace, transport=transport
                ),
                profile_client=HttpProfileGatewayClient(
                    SETTINGS.marketplace, transport=transport
                ),
            )
        self.state = self.runtime.dispatcher.fsm.get_context(
            bot=bot, chat_id=123, user_id=123
        )
        self.sender: dict[str, object] = {
            "id": 123,
            "first_name": NAME,
            "username": "visitor",
            "is_bot": False,
        }
        self.chat_type = "private"

    async def feed(self, *, token: str | None = None, text: str | None = None) -> None:
        self.session.reset_mock()
        self.http.reset_mock()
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
                    | {"from": {"id": 42, "first_name": "Bot", "is_bot": True}},
                }
            }
        )
        await self.runtime.dispatcher.feed_update(
            self.runtime.bot, Update.model_validate({"update_id": 1, **event})
        )
        assert await self.state.get_data() == {}

    async def interact(
        self,
        token: str | None = None,
        *,
        text: str | None = None,
        response: dict[str, object] | None = None,
        status: int = 200,
    ) -> str:
        self.http.return_value = httpx.Response(status, json=response)
        await self.feed(token=token, text=text)
        if response is None:
            self.http.assert_not_awaited()
        else:
            self.http.assert_awaited_once()
        if token:
            assert self.answer.text is None
        return self.reply.text

    def check_request(self, method: str, path: str, body: object = None) -> str:
        [call] = self.http.await_args_list
        request: httpx.Request = call.args[0]
        assert (request.method, request.url.path) == (method, path)
        assert (json.loads(request.content) if request.content else None) == body
        assert request.headers["X-Actor-Telegram-User-Id"] == "123"
        assert request.headers["X-Actor-Telegram-Username"] == "visitor"
        return request.headers["X-Correlation-Id"]

    @property
    def answer(self) -> AnswerCallbackQuery:
        [answer] = [
            c.args[1]
            for c in self.session.await_args_list
            if isinstance(c.args[1], AnswerCallbackQuery)
        ]
        assert answer.callback_query_id == "click"
        return answer

    @property
    def reply(self) -> SendMessage:
        [reply] = [
            c.args[1]
            for c in self.session.await_args_list
            if isinstance(c.args[1], SendMessage)
        ]
        assert reply.parse_mode == ParseMode.HTML and NAME not in reply.text
        return reply

    @property
    def buttons(self) -> set[str]:
        markup = self.reply.reply_markup
        assert isinstance(markup, InlineKeyboardMarkup)
        tokens = set()
        for row in markup.inline_keyboard:
            for button in row:
                token = button.callback_data
                assert token and len(token.encode("ascii")) <= 64
                assert token not in tokens and any("А" <= c <= "я" for c in button.text)
                tokens.add(token)
        return tokens

    async def main_menu(self) -> None:
        await self.interact("prof:back_main", response=ENTRY)
        self.check_request("POST", "/api/v1/identity/enter", {})
        assert "nav:my_profile" in self.buttons
        assert await self.state.get_state() is None


@pytest.fixture
async def chat() -> AsyncIterator[Chat]:
    visitor = Chat()
    try:
        yield visitor
    finally:
        await visitor.runtime.aclose()


async def test_open_profile(chat: Chat) -> None:
    text = await chat.interact("nav:my_profile", response=PROFILE)
    chat.check_request("GET", ME)
    assert chat.buttons == OVERVIEW
    for value in (
        NAME,
        "@visitor",
        *LEGAL.values(),
        "Телефон: не указан",
        "Почта: не указана",
    ):
        assert escape(value) in text
    assert "Условия" in text and "Уведомление" in text and "Показ контактов" in text


@pytest.mark.parametrize(
    ("token", "field", "bad", "valid", "hint"),
    [
        ("edit_name", "display_name", "   ", NAME, "имя"),
        ("set_phone", "phone", "123", PHONE, "+"),
        ("set_email", "email", "invalid", EMAIL, "почт"),
    ],
)
async def test_edit_correction_and_start(
    chat: Chat, token: str, field: str, bad: str, valid: str, hint: str
) -> None:
    prompt = await chat.interact("prof:" + token)
    step = f"ProfileStates:waiting_{field}"
    assert hint in prompt and chat.buttons == {"prof:back_profile"}
    assert await chat.state.get_state() == step
    assert hint in await chat.interact(text=bad)
    assert await chat.state.get_state() == step
    assert chat.buttons == {"prof:back_profile"}
    saved = await chat.interact(text=valid, response=PROFILE | {field: valid})
    chat.check_request("PATCH", ME + "/profile", {field: valid})
    assert "Изменения сохранены" in saved and escape(valid) in saved
    assert await chat.state.get_state() is None
    await chat.interact("prof:" + token)
    await chat.interact(text="/start", response=ENTRY)
    chat.check_request("POST", "/api/v1/identity/enter", {})
    assert "nav:my_profile" in chat.buttons and await chat.state.get_state() is None


@pytest.mark.parametrize(
    ("field", "first", "second"),
    [
        ("phone", PHONE, "+12025550124"),
        ("email", EMAIL, "new@example.test"),
    ],
)
async def test_replace_and_clear(
    chat: Chat, field: str, first: str, second: str
) -> None:
    await chat.interact("nav:my_profile", response=PROFILE | {field: first})
    clear = "prof:clear_" + field
    assert chat.buttons == OVERVIEW | {clear}
    await chat.interact("prof:set_" + field)
    saved = await chat.interact(text=second, response=PROFILE | {field: second})
    chat.check_request("PATCH", ME + "/profile", {field: second})
    assert second in saved and escape(first) not in saved
    cleared = await chat.interact(clear, response=PROFILE)
    chat.check_request("PATCH", ME + "/profile", {field: None})
    assert second not in cleared and chat.buttons == OVERVIEW


async def test_disclosure_independent_of_contacts_and_legal_records(chat: Chat) -> None:
    previous = {"action": "GRANTED", "version": "old"}
    stale = await chat.interact(
        "nav:my_profile", response=PROFILE | {"direct_contact_disclosure": previous}
    )
    assert chat.buttons == OVERVIEW
    assert "требуется новое согласие" in stale
    for token, action in [("grant", "GRANTED"), ("withdraw", "WITHDRAWN")]:
        record = {"action": action, "version": SETTINGS.disclosure_consent_version}
        text = await chat.interact(
            f"prof:{token}_disclosure",
            response=PROFILE | {"direct_contact_disclosure": record},
        )
        chat.check_request("POST", ME + "/direct-contact-disclosure", record)
        assert escape(record["version"]) in text
        expected = "согласие дано" if action == "GRANTED" else "согласие отозвано"
        assert expected in text
        assert all(escape(version) in text for version in LEGAL.values())
        assert ("prof:withdraw_disclosure" in chat.buttons) == (action == "GRANTED")
        assert ("prof:grant_disclosure" in chat.buttons) == (action == "WITHDRAWN")
    await chat.main_menu()


@pytest.mark.parametrize(
    ("token", "field"), [("withdraw_terms", TERMS), ("withdraw_privacy", PRIVACY)]
)
async def test_separate_withdrawal_and_renewal(
    chat: Chat, token: str, field: str
) -> None:
    await chat.interact("prof:withdraw_legal")
    assert chat.buttons == {
        "prof:withdraw_terms",
        "prof:withdraw_privacy",
        "prof:back_profile",
    }
    required = PROFILE | {
        field: None,
        "registration_state": "REGISTERED_REQUIRES_LEGAL_RECORDS",
    }
    withdrawn = await chat.interact("prof:" + token, response=required)
    assert ("не приняты" in withdrawn) == (field == TERMS)
    assert ("ознакомление не подтверждено" in withdrawn) == (field == PRIVACY)
    chat.check_request("PUT", ME + "/legal-records", {field: None})
    assert chat.buttons == RENEW
    await chat.interact("nav:update_legal", response=required)
    chat.check_request("GET", ME)
    assert chat.buttons == RENEW
    for button, version in (
        ("view_terms", LEGAL[TERMS]),
        ("view_privacy", LEGAL[PRIVACY]),
    ):
        assert escape(version) in await chat.interact("prof:" + button)
        assert chat.buttons == {"prof:back_profile"}
    await chat.interact("prof:renew_legal", response=PROFILE)
    chat.check_request("PUT", ME + "/legal-records", LEGAL)
    assert chat.buttons == OVERVIEW
    await chat.main_menu()


@pytest.mark.parametrize(
    ("status", "hint"),
    [
        (403, "нет доступа"),
        (404, "зарегистрироваться"),
        (409, "Данные изменились"),
        (429, "Слишком много попыток"),
        (503, "временно недоступен"),
    ],
)
async def test_failure_and_retry(chat: Chat, status: int, hint: str) -> None:
    await chat.interact("prof:set_phone")
    text = await chat.interact(
        text=PHONE, status=status, response={"error": {"message": PHONE}}
    )
    assert hint in text and PHONE not in text and chat.buttons == {"prof:retry"}
    assert await chat.state.get_state() is None
    await chat.interact("prof:retry", response=PROFILE)
    chat.check_request("GET", ME)
    assert chat.buttons == OVERVIEW


async def test_unknown_callback_preserves_edit_and_back_cancels(chat: Chat) -> None:
    await chat.interact("prof:set_email")
    await chat.feed(token="prof:tampered")
    chat.http.assert_not_awaited()
    assert chat.answer.text == "Эта кнопка недоступна."
    chat.session.assert_awaited_once()
    assert await chat.state.get_state() == "ProfileStates:waiting_email"
    await chat.interact("prof:back_profile", response=PROFILE)
    chat.check_request("GET", ME)
    assert await chat.state.get_state() is None
    assert "/start" in await chat.interact("nav:view_help")


@pytest.mark.parametrize(
    "sender", [{"is_bot": True}, {"username": "bad!"}, {"id": 0}, {}]
)
async def test_untrusted_events(chat: Chat, sender: dict[str, object]) -> None:
    await chat.interact("prof:set_phone")
    if sender:
        chat.sender.update(sender)
    else:
        chat.chat_type = "group"
    for event in (
        {"token": "prof:clear_phone"},
        {"token": "nav:my_profile"},
        {"text": PHONE},
        {"text": "/start@another_bot"},
    ):
        await chat.feed(**event)
        chat.session.assert_not_awaited()
        chat.http.assert_not_awaited()
    assert await chat.state.get_state() == "ProfileStates:waiting_phone"


async def test_correlated_sanitized_logs(
    chat: Chat, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    stream = StringIO()
    caplog.set_level(logging.DEBUG)
    logger = logging.getLogger("telegram_gateway")
    monkeypatch.setattr(logger, "handlers", [])
    monkeypatch.setattr(logger, "propagate", True)
    for name in ("telegram_gateway", "httpx", "httpcore", "aiogram.event"):
        target = logging.getLogger(name)
        monkeypatch.setattr(target, "level", target.level)
    configure_gateway_logging(level=logging.DEBUG, stream=stream)
    traces = []
    for token, field, value in [
        ("edit_name", "display_name", NAME),
        ("set_phone", "phone", PHONE),
        ("set_email", "email", EMAIL),
    ]:
        await chat.interact("prof:" + token)
        await chat.interact(text=value, response=PROFILE | {field: value})
        traces.append(chat.check_request("PATCH", ME + "/profile", {field: value}))
    await chat.interact(
        "prof:grant_disclosure", response={"error": {"message": NAME}}, status=403
    )
    traces.append(
        chat.check_request(
            "POST",
            ME + "/direct-contact-disclosure",
            {"action": "GRANTED", "version": SETTINGS.disclosure_consent_version},
        )
    )
    assert len(set(traces)) == 4
    lines = stream.getvalue().splitlines()
    for trace in traces:
        assert UUID(trace).version == 4
        assert any(
            f"correlation_id={trace} " in line and "status=handled" in line
            for line in lines
        )
    assert any(
        f"correlation_id={traces[-1]} " in line and "error_code=FORBIDDEN" in line
        for line in lines
    )
    logs = stream.getvalue() + repr([vars(record) for record in caplog.records])
    for secret in (
        NAME,
        "Имя",
        PHONE,
        EMAIL,
        "example.test",
        "visitor",
        "display_name",
        "phone",
        "email",
        "prof:",
        SETTINGS.bot_token,
        SETTINGS.marketplace.service_token,
        "http://",
        "https://",
        "redis://",
    ):
        assert secret not in logs

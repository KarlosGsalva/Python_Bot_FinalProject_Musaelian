"""Gateway update logging with a fake Telegram session, FSM and Marketplace."""

import asyncio
import logging
import re
from collections.abc import Iterator
from io import StringIO
from unittest.mock import AsyncMock, patch
from uuid import UUID

import httpx
import pytest
from aiogram import Bot
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.methods import SendMessage
from aiogram.types import Update

from telegram_gateway.bot import __main__ as cli
from telegram_gateway.bot.app import create_gateway_runtime
from telegram_gateway.bot.entry_handlers import RegistrationStates
from telegram_gateway.bot.settings import GatewayRuntimeSettings
from telegram_gateway.identity.infrastructure.http_client import (
    HttpIdentityGatewayClient,
)
from telegram_gateway.logging import (
    active_correlation_id,
    configure_gateway_logging,
    log_client_error,
    log_update_outcome,
)

ENV = {
    "TELEGRAM_BOT_TOKEN": "42:" + "fake_token_" * 3,
    "GATEWAY_MARKETPLACE_BASE_URL": "http://private-marketplace.test",
    "GATEWAY_MARKETPLACE_SERVICE_TOKEN": "fake-service-token",
    "GATEWAY_REDIS_URL": "redis://gateway_fsm:fake-password@127.0.0.1/0",
    "GATEWAY_TERMS_VERSION": "terms-v1",
    "GATEWAY_PRIVACY_NOTICE_VERSION": "privacy-v1",
}
UPDATES = "telegram_gateway.bot.updates"
CLIENT = "telegram_gateway.identity.client"
DIAGNOSTIC = "private-diagnostic"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, logging.INFO),
        ("debug", logging.DEBUG),
        ("InFo", logging.INFO),
        ("WARNING", logging.WARNING),
        ("Error", logging.ERROR),
        ("critical", logging.CRITICAL),
    ],
)
def test_log_level(raw: str | None, expected: int) -> None:
    env = ENV.copy()
    if raw is not None:
        env["GATEWAY_LOG_LEVEL"] = raw
    assert GatewayRuntimeSettings.from_env(env).log_level == expected


@pytest.mark.parametrize("raw", ["", " info", "WARN", "10", "ınfo", DIAGNOSTIC])
def test_invalid_level(raw: str) -> None:
    with pytest.raises(ValueError) as caught:
        GatewayRuntimeSettings.from_env(ENV | {"GATEWAY_LOG_LEVEL": raw})
    assert caught.value.args == ("GATEWAY_LOG_LEVEL",)


@pytest.fixture
def gateway(monkeypatch: pytest.MonkeyPatch) -> Iterator[logging.Logger]:
    logger = logging.getLogger("telegram_gateway")
    levels = {
        logging.getLogger(n): logging.getLogger(n).level
        for n in ("httpx", "httpcore", "aiogram.event")
    }
    levels[logger] = logger.level
    monkeypatch.setattr(logger, "handlers", [])
    monkeypatch.setattr(logger, "propagate", True)
    try:
        yield logger
    finally:
        for handler in logger.handlers.copy():
            logger.removeHandler(handler)
            handler.close()
        for target, level in levels.items():
            target.setLevel(level)


def test_cli_configures_logging_before_runtime(
    gateway: logging.Logger, monkeypatch: pytest.MonkeyPatch
) -> None:
    for key, value in (ENV | {"GATEWAY_LOG_LEVEL": "critical"}).items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("GATEWAY_UPDATE_MODE", raising=False)
    gateway.setLevel(logging.DEBUG)

    def verify(settings: GatewayRuntimeSettings) -> AsyncMock:
        assert gateway.level == logging.CRITICAL
        assert gateway.handlers
        return AsyncMock()

    with patch.object(cli, "create_gateway_runtime", side_effect=verify):
        assert cli.main() == 0


def test_sanitized_configuration(
    gateway: logging.Logger, caplog: pytest.LogCaptureFixture
) -> None:
    logging.getLogger("httpx").setLevel(logging.DEBUG)
    logging.getLogger("httpcore").setLevel(logging.ERROR)
    first, second = StringIO(), StringIO()
    configure_gateway_logging(stream=first)
    [old] = gateway.handlers
    with patch.object(old, "close", wraps=old.close) as close:
        assert configure_gateway_logging(stream=second) is gateway
        close.assert_called_once()
    assert len(gateway.handlers) == 1 and gateway.propagate
    assert logging.getLogger("httpx").level == logging.WARNING
    assert logging.getLogger("httpcore").level == logging.ERROR
    controls = "".join(map(chr, [*range(32), 127]))
    try:
        raise RuntimeError(DIAGNOSTIC)
    except RuntimeError:
        logging.getLogger(UPDATES).exception("safe%sline", controls, stack_info=True)
    [record] = caplog.records
    assert record.exc_info is record.exc_text is record.stack_info is None
    assert DIAGNOSTIC not in caplog.text
    assert first.getvalue() == ""
    assert re.fullmatch(
        r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ ERROR telegram_gateway\.bot\.updates "
        r"correlation_id=- safeline\n",
        second.getvalue(),
    )


def test_closed_fields(
    gateway: logging.Logger, caplog: pytest.LogCaptureFixture
) -> None:
    stream = StringIO()
    configure_gateway_logging(stream=stream)
    log_update_outcome(update_type=DIAGNOSTIC, status="handled", duration_ms=1)
    log_update_outcome(update_type="message", status=DIAGNOSTIC, duration_ms=1)
    log_client_error(operation=DIAGNOSTIC, error_code="FORBIDDEN")
    log_client_error(operation="enter", error_code=DIAGNOSTIC)
    log_update_outcome(
        update_type="message",
        status="handled",
        duration_ms=1.23456,
        failure_type=DIAGNOSTIC,
    )
    log_client_error(
        operation="register", error_code="FORBIDDEN", failure_type="raw text"
    )
    assert DIAGNOSTIC not in stream.getvalue() + caplog.text
    assert "raw text" not in stream.getvalue() + caplog.text
    assert "update_type=message status=handled duration_ms=1.235" in stream.getvalue()
    assert "operation=register error_code=FORBIDDEN" in stream.getvalue()


FALLBACK = "Сервис временно недоступен. Попробуйте позже."
PRIVATE = (
    ENV["TELEGRAM_BOT_TOKEN"],
    ENV["GATEWAY_MARKETPLACE_BASE_URL"],
    ENV["GATEWAY_MARKETPLACE_SERVICE_TOKEN"],
    ENV["GATEWAY_REDIS_URL"],
    "fake-password",
    "PrivateName",
    "hidden_handle",
    "private-message",
    "link_secret",
    "private-callback",
    "fsm-secret",
    "waiting_privacy_acknowledgment",
    "private@example.test",
    "+123456789",
    DIAGNOSTIC,
    "Traceback",
    "Stack (most recent call last)",
)


def update(
    user: int = 123,
    *,
    text: str = "/start link_secret",
    callback: str | None = None,
    chat_type: str = "private",
    edited: bool = False,
) -> Update:
    sender = {
        "id": user,
        "first_name": "PrivateName",
        "username": "hidden_handle",
        "is_bot": False,
    }
    message = {
        "message_id": 1,
        "date": 123,
        "chat": {"type": chat_type, "id": user},
        "from": sender,
        "text": text,
    }
    if callback:
        return Update.model_validate(
            {
                "update_id": user,
                "callback_query": {
                    "id": "click",
                    "chat_instance": "chat",
                    "from": sender,
                    "data": callback,
                    "message": message,
                },
            }
        )
    key = "edited_message" if edited else "message"
    return Update.model_validate({"update_id": user, key: message})


class Interaction:
    def __init__(self) -> None:
        self.http = AsyncMock()
        self.session = AsyncMock()
        settings = GatewayRuntimeSettings.from_env(ENV)
        client = HttpIdentityGatewayClient(
            settings.marketplace, transport=httpx.MockTransport(self.http)
        )
        self.storage = MemoryStorage()
        with patch(
            "telegram_gateway.bot.app.create_fsm_storage", return_value=self.storage
        ):
            self.runtime = create_gateway_runtime(
                settings,
                bot=Bot(settings.bot_token, session=self.session),
                identity_client=client,
            )

    async def feed(self, event: Update) -> None:
        await self.runtime.dispatcher.feed_update(self.runtime.bot, event)
        assert active_correlation_id() is None

    @property
    def replies(self) -> list[str]:
        return [
            call.args[1].text
            for call in self.session.await_args_list
            if isinstance(call.args[1], SendMessage)
        ]


@pytest.fixture
def interaction(
    gateway: logging.Logger, caplog: pytest.LogCaptureFixture
) -> Iterator[Interaction]:
    caplog.set_level(logging.DEBUG)
    stream = StringIO()
    configure_gateway_logging(level=logging.DEBUG, stream=stream)
    chat = Interaction()
    yield chat
    asyncio.run(chat.runtime.aclose())
    records = caplog.get_records("call")
    output = stream.getvalue() + repr([vars(record) for record in records])
    output += repr(chat.replies)
    for secret in PRIVATE:
        assert secret not in output
    for record in records:
        if record.name in {CLIENT, UPDATES}:
            assert record.exc_info is record.exc_text is record.stack_info is None
            assert (
                f"correlation_id={vars(record)['correlation_id']} " in stream.getvalue()
            )


def records_for(caplog: pytest.LogCaptureFixture, name: str) -> list[dict[str, object]]:
    return [vars(record) for record in caplog.records if record.name == name]


@pytest.mark.parametrize(
    ("status", "code", "level", "reply"),
    [
        (
            401,
            "UNAUTHORIZED_SERVICE",
            logging.ERROR,
            "Вход временно недоступен. Попробуйте позже.",
        ),
        (
            429,
            "RATE_LIMITED",
            logging.WARNING,
            "Слишком много попыток. Попробуйте позже.",
        ),
        (503, "UNAVAILABLE", logging.WARNING, FALLBACK),
        (
            200,
            "INVALID_RESPONSE",
            logging.ERROR,
            "Не удалось проверить данные учётной записи. Повторите вход.",
        ),
        (None, "UNAVAILABLE", logging.WARNING, FALLBACK),
    ],
)
def test_http_errors(
    interaction: Interaction,
    caplog: pytest.LogCaptureFixture,
    status: int | None,
    code: str,
    level: int,
    reply: str,
) -> None:
    if status is None:
        interaction.http.side_effect = httpx.ReadTimeout(" ".join(PRIVATE))
    else:
        interaction.http.return_value = httpx.Response(
            status,
            text=" ".join(PRIVATE),
            headers={"Content-Type": "application/json", "X-Correlation-Id": "server"},
        )
    asyncio.run(interaction.feed(update()))
    assert interaction.replies == [reply]
    request = interaction.http.call_args.args[0]
    trace = request.headers["X-Correlation-Id"]
    assert UUID(trace).version == 4 and str(UUID(trace)) == trace
    assert (
        request.headers["Authorization"]
        == "Bearer " + ENV["GATEWAY_MARKETPLACE_SERVICE_TOKEN"]
    )
    [client] = records_for(caplog, CLIENT)
    [outcome] = records_for(caplog, UPDATES)
    assert client["correlation_id"] == outcome["correlation_id"] == trace
    assert client["levelno"] == level and client["error_code"] == code
    assert client["operation"] == "enter"
    if status is None:
        assert client["failure_type"] == "ReadTimeout"
    assert outcome["levelno"] == logging.INFO and outcome["status"] == "handled"
    assert outcome["update_type"] == "message" and "failure_type" not in outcome
    duration = outcome["duration_ms"]
    assert (
        isinstance(duration, float) and duration >= 0 and round(duration, 3) == duration
    )


def test_concurrent_updates(
    interaction: Interaction, caplog: pytest.LogCaptureFixture
) -> None:
    barrier = asyncio.Barrier(2)
    traces: dict[str, str] = {}

    async def respond(request: httpx.Request) -> httpx.Response:
        trace = request.headers["X-Correlation-Id"]
        traces[request.headers["X-Actor-Telegram-User-Id"]] = trace
        await barrier.wait()
        assert active_correlation_id() == trace
        return httpx.Response(503)

    async def exercise() -> None:
        interaction.http.side_effect = respond
        async with asyncio.timeout(5):
            await asyncio.gather(
                interaction.feed(update(1)),
                interaction.feed(update(2, callback="nav:search")),
            )

    asyncio.run(exercise())
    assert len(set(traces.values())) == 2
    assert {
        row["update_type"]: row["correlation_id"]
        for row in records_for(caplog, UPDATES)
    } == {"message": traces["1"], "callback_query": traces["2"]}
    assert {row["correlation_id"] for row in records_for(caplog, CLIENT)} == set(
        traces.values()
    )


def test_registration_error(
    interaction: Interaction, caplog: pytest.LogCaptureFixture
) -> None:
    async def exercise() -> None:
        state = interaction.runtime.dispatcher.fsm.get_context(
            bot=interaction.runtime.bot, chat_id=123, user_id=123
        )
        await state.set_state(RegistrationStates.waiting_privacy_acknowledgment)
        await state.set_data(
            {
                "display_name": "PrivateName",
                "pending_deep_link": "fsm-secret",
                "accepted_terms_version": "terms-v1",
            }
        )
        interaction.http.return_value = httpx.Response(503)
        await interaction.feed(update(callback="reg:ack_privacy"))

    asyncio.run(exercise())
    assert interaction.replies == [FALLBACK]
    [client] = records_for(caplog, CLIENT)
    [outcome] = records_for(caplog, UPDATES)
    assert client["operation"] == "register" and client["error_code"] == "UNAVAILABLE"
    request = interaction.http.call_args.args[0]
    assert b"PrivateName" in request.content
    assert (
        client["correlation_id"]
        == outcome["correlation_id"]
        == request.headers["X-Correlation-Id"]
    )


def test_ignored_updates(
    interaction: Interaction, caplog: pytest.LogCaptureFixture
) -> None:
    async def exercise() -> None:
        await interaction.feed(update(text="private-message"))
        await interaction.feed(update(edited=True))
        await interaction.feed(update(callback="private-callback"))

    asyncio.run(exercise())
    outcomes = records_for(caplog, UPDATES)
    assert [(row["update_type"], row["status"]) for row in outcomes] == [
        ("message", "ignored"),
        ("other", "ignored"),
        ("callback_query", "handled"),
    ]
    assert len({row["correlation_id"] for row in outcomes}) == 3
    interaction.http.assert_not_called()


@pytest.mark.parametrize(
    ("chat_type", "fail_send"),
    [("private", False), ("private", True), ("group", False)],
)
def test_fsm_error(
    interaction: Interaction,
    caplog: pytest.LogCaptureFixture,
    chat_type: str,
    fail_send: bool,
) -> None:
    traces = []

    async def fail(*args: object, **kwargs: object) -> None:
        traces.append(active_correlation_id())
        raise RuntimeError(" ".join(PRIVATE))

    if fail_send:
        interaction.session.side_effect = RuntimeError(DIAGNOSTIC)
    with patch.object(interaction.storage, "get_state", side_effect=fail):
        asyncio.run(
            interaction.feed(
                update(
                    chat_type=chat_type,
                    callback="private-callback" if fail_send else None,
                )
            )
        )
    assert interaction.replies == ([FALLBACK] if chat_type == "private" else [])
    interaction.http.assert_not_called()
    [outcome] = records_for(caplog, UPDATES)
    assert traces == [outcome["correlation_id"]]
    assert UUID(str(traces[0])).version == 4
    assert outcome["levelno"] == logging.ERROR and outcome["status"] == "error"
    assert outcome["failure_type"] == "RuntimeError"


def test_unknown_update_never_logs_raw_event(
    interaction: Interaction, caplog: pytest.LogCaptureFixture
) -> None:
    unknown = Update.model_validate({"update_id": 1, "future_event": "private-message"})
    with pytest.warns(RuntimeWarning, match="Detected unknown update type"):
        asyncio.run(interaction.feed(unknown))
    [outcome] = records_for(caplog, UPDATES)
    assert (outcome["update_type"], outcome["status"]) == ("other", "ignored")
    assert interaction.replies == []


def test_encoding_failure(
    interaction: Interaction, caplog: pytest.LogCaptureFixture
) -> None:
    interaction.http.side_effect = UnicodeEncodeError(
        "ascii", DIAGNOSTIC, 0, 1, DIAGNOSTIC
    )
    asyncio.run(interaction.feed(update()))
    [client] = records_for(caplog, CLIENT)
    assert client["error_code"] == "VALIDATION_ERROR"
    assert client["failure_type"] == "UnicodeEncodeError"
    assert client["levelno"] == logging.WARNING
    assert interaction.replies[0].startswith("Введите имя")

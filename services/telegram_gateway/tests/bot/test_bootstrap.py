"""Gateway bootstrap without Telegram, Marketplace or Redis servers."""

import ast
import subprocess
import sys
from asyncio import run
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiogram import Bot
from aiogram.enums import ParseMode
from aiogram.fsm.storage.base import DefaultKeyBuilder
from aiogram.fsm.storage.redis import RedisStorage
from redis.asyncio import Redis
from redis.exceptions import AuthenticationError

from telegram_gateway.bot.app import create_gateway_runtime
from telegram_gateway.bot.settings import GatewayRuntimeSettings
from telegram_gateway.identity.application.entry import EntryInteractionService
from telegram_gateway.identity.contract import (
    GatewayEntryResponse,
    GatewayRegistrationState,
    GatewayTelegramActor,
)
from telegram_gateway.identity.infrastructure.http_client import (
    HttpIdentityGatewayClient,
)

TOKEN = "42:" + "abCD_9-" * 4
ENV = {
    "TELEGRAM_BOT_TOKEN": TOKEN,
    "GATEWAY_MARKETPLACE_BASE_URL": "http://127.0.0.1:8000",
    "GATEWAY_MARKETPLACE_SERVICE_TOKEN": "test-service-token",
    "GATEWAY_REDIS_URL": "redis://gateway_fsm:disposable@127.0.0.1:6380/0",
    "GATEWAY_FSM_TTL_SECONDS": "120",
}


def test_settings_use_only_supplied_mapping(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GATEWAY_UPDATE_MODE", "webhook")
    settings = GatewayRuntimeSettings.from_env(ENV)
    assert settings.bot_token == TOKEN
    assert settings.update_mode == "polling"
    assert settings == GatewayRuntimeSettings.from_env(
        ENV | {"GATEWAY_UPDATE_MODE": "polling"}
    )
    assert (
        settings.marketplace.service_token == ENV["GATEWAY_MARKETPLACE_SERVICE_TOKEN"]
    )
    assert settings.redis.redis_url == ENV["GATEWAY_REDIS_URL"]
    assert settings.redis.fsm_ttl_seconds == 120
    for secret in (
        TOKEN,
        settings.marketplace.service_token,
        "disposable",
        "127.0.0.1",
    ):
        assert secret not in repr(settings)


@pytest.mark.parametrize(
    "token",
    [
        None,
        "",
        "invalid",
        "42:short",
        "0" + TOKEN,
        "1" * 20 + TOKEN[2:],
        TOKEN + "\n",
        TOKEN + "!",
        TOKEN + "é",
        "０" + TOKEN,
    ],
)
def test_invalid_token(token: str | None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", TOKEN)
    environ = ENV.copy()
    if token is None:
        del environ["TELEGRAM_BOT_TOKEN"]
    else:
        environ["TELEGRAM_BOT_TOKEN"] = token
    with pytest.raises(ValueError) as error:
        GatewayRuntimeSettings.from_env(environ)
    assert error.value.args == ("TELEGRAM_BOT_TOKEN",)


def test_reused_token() -> None:
    with pytest.raises(ValueError) as error:
        GatewayRuntimeSettings.from_env(
            ENV | {"GATEWAY_MARKETPLACE_SERVICE_TOKEN": TOKEN}
        )
    assert error.value.args == ("TELEGRAM_BOT_TOKEN",)


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("GATEWAY_UPDATE_MODE", "webhook"),
        ("GATEWAY_UPDATE_MODE", "POLLING"),
        ("GATEWAY_UPDATE_MODE", " polling"),
        ("GATEWAY_UPDATE_MODE", ""),
        ("GATEWAY_REDIS_URL", "redis://wrong:private@localhost"),
        ("GATEWAY_MARKETPLACE_BASE_URL", "http://wrong:private@localhost"),
    ],
)
def test_invalid_environment(name: str, value: str) -> None:
    with pytest.raises(ValueError) as error:
        GatewayRuntimeSettings.from_env(ENV | {name: value})
    assert error.value.args == (name,)


def test_lazy_runtime() -> None:
    settings = GatewayRuntimeSettings.from_env(ENV)
    with (
        patch("socket.socket.connect", side_effect=AssertionError) as connect,
        patch("socket.getaddrinfo", side_effect=AssertionError) as resolve,
    ):
        runtime = create_gateway_runtime(settings)
        connect.assert_not_called()
        resolve.assert_not_called()
    try:
        assert runtime.settings is settings
        assert runtime.bot.token == TOKEN
        assert runtime.bot.default.parse_mode == ParseMode.HTML
        assert isinstance(runtime.storage, RedisStorage)
        assert runtime.dispatcher.storage is runtime.storage
        assert runtime.storage.redis is runtime.redis
        assert isinstance(runtime.storage.key_builder, DefaultKeyBuilder)
        assert runtime.storage.key_builder.prefix == "gateway:fsm"
        assert runtime.storage.state_ttl == runtime.storage.data_ttl == 120
        assert isinstance(runtime.identity_client, HttpIdentityGatewayClient)
        assert isinstance(runtime.entry_service, EntryInteractionService)
        actor = GatewayTelegramActor(42)
        response = GatewayEntryResponse(GatewayRegistrationState.UNREGISTERED, None)
        with patch.object(
            runtime.identity_client, "enter", return_value=response
        ) as enter:
            run(runtime.entry_service.handle_start(actor))
            enter.assert_awaited_once_with(actor, correlation_id=None)
    finally:
        run(runtime.aclose())


@pytest.mark.parametrize("failure", [None, "redis", "polling", "close"])
def test_polling_lifecycle(failure: str | None) -> None:
    bot = MagicMock(spec=Bot, session=MagicMock())
    bot.session.close = AsyncMock()
    redis = MagicMock(spec=Redis)
    redis.ping = AsyncMock()
    client = MagicMock(spec=HttpIdentityGatewayClient)
    runtime = create_gateway_runtime(
        GatewayRuntimeSettings.from_env(ENV),
        bot=bot,
        redis=redis,
        identity_client=client,
    )
    assert runtime.bot is bot
    assert runtime.redis is redis
    assert runtime.identity_client is client
    redis.ping.assert_not_called()

    async def poll(*args: object, **kwargs: object) -> None:
        redis.ping.assert_awaited_once_with()
        if failure == "polling":
            raise RuntimeError("polling")

    with (
        patch.object(runtime.dispatcher, "start_polling", side_effect=poll) as start,
        patch.object(runtime.storage, "close") as close,
    ):
        if failure == "redis":
            redis.ping.side_effect = AuthenticationError("redis")
        if failure == "close":
            close.side_effect = RuntimeError("close")
        if failure:
            error = AuthenticationError if failure == "redis" else RuntimeError
            with pytest.raises(error, match=failure):
                run(runtime.run_polling(allowed_updates=["message"]))
        else:
            run(runtime.run_polling(allowed_updates=["message"]))

        if failure == "redis":
            start.assert_not_called()
        else:
            start.assert_awaited_once_with(bot, allowed_updates=["message"])
        close.assert_awaited_once_with()
        client.aclose.assert_awaited_once_with()
        bot.session.close.assert_awaited_once_with()


@pytest.mark.parametrize("token", [None, "invalid-sensitive-token"])
def test_invalid_cli_configuration(token: str | None, tmp_path: Path) -> None:
    environ = ENV.copy()
    if token is None:
        del environ["TELEGRAM_BOT_TOKEN"]
    else:
        environ["TELEGRAM_BOT_TOKEN"] = token
    result = subprocess.run(
        [sys.executable, "-I", "-B", "-m", "telegram_gateway.bot"],
        env=environ,
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 1
    assert result.stderr == "TELEGRAM_BOT_TOKEN\n"
    assert result.stdout == ""


@pytest.mark.parametrize("layer", ["domain", "application"])
def test_identity_core_imports(layer: str) -> None:
    root = Path(__file__).parents[2] / "src/telegram_gateway/identity" / layer
    files = list(root.rglob("*.py"))
    assert files
    for path in files:
        imports: set[str] = set()
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                imports.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imports.add(node.module.split(".")[0])
        assert imports.isdisjoint({"aiogram", "redis", "httpx", "marketplace"}), path

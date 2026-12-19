"""Gateway bootstrap without Telegram, Marketplace or Redis servers."""

import ast
import subprocess
import sys
from asyncio import run
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest
from aiogram import Bot
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramRetryAfter
from aiogram.fsm.storage.base import DefaultKeyBuilder
from aiogram.fsm.storage.memory import SimpleEventIsolation
from aiogram.fsm.storage.redis import RedisStorage
from aiogram.methods import AnswerCallbackQuery, SendMessage, SendPhoto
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
from telegram_gateway.identity.infrastructure.moderator_client import (
    HttpModeratorAdminGatewayClient,
)
from telegram_gateway.identity.infrastructure.profile_client import (
    HttpProfileGatewayClient,
)
from telegram_gateway.listings.application.drafts import ListingDraftInteractionService
from telegram_gateway.listings.application.lifecycle import (
    ListingLifecycleInteractionService,
)
from telegram_gateway.listings.application.moderation import (
    ListingModerationInteractionService,
)
from telegram_gateway.listings.infrastructure.draft_client import (
    HttpListingDraftGatewayClient,
)
from telegram_gateway.listings.infrastructure.lifecycle_client import (
    HttpListingLifecycleGatewayClient,
)
from telegram_gateway.listings.infrastructure.moderation_client import (
    HttpListingModerationGatewayClient,
)
from telegram_gateway.listings.infrastructure.submission_client import (
    HttpListingSubmissionGatewayClient,
)

TOKEN = "42:" + "abCD_9-" * 4
ENV = {
    "TELEGRAM_BOT_TOKEN": TOKEN,
    "GATEWAY_MARKETPLACE_BASE_URL": "http://127.0.0.1:8000",
    "GATEWAY_MARKETPLACE_SERVICE_TOKEN": "test-service-token",
    "GATEWAY_REDIS_URL": "redis://gateway_fsm:disposable@127.0.0.1:6380/0",
    "GATEWAY_FSM_TTL_SECONDS": "120",
    "GATEWAY_TERMS_VERSION": " terms-v1 ",
    "GATEWAY_PRIVACY_NOTICE_VERSION": " privacy-v1 ",
}


def test_settings_use_only_supplied_mapping(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GATEWAY_UPDATE_MODE", "webhook")
    settings = GatewayRuntimeSettings.from_env(ENV)
    assert settings.bot_token == TOKEN
    assert settings.terms_version == "terms-v1"
    assert settings.privacy_notice_version == "privacy-v1"
    assert settings.disclosure_consent_version == "disclosure-v1"
    override = GatewayRuntimeSettings.from_env(
        ENV | {"GATEWAY_DISCLOSURE_CONSENT_VERSION": " disclosure-v2 "}
    )
    assert override.disclosure_consent_version == "disclosure-v2"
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
        ("GATEWAY_DISCLOSURE_CONSENT_VERSION", "  "),
        ("GATEWAY_DISCLOSURE_CONSENT_VERSION", "secret\t"),
        ("GATEWAY_DISCLOSURE_CONSENT_VERSION", "v\u2028x"),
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


@pytest.mark.parametrize(
    "key", ["GATEWAY_TERMS_VERSION", "GATEWAY_PRIVACY_NOTICE_VERSION"]
)
@pytest.mark.parametrize(
    "value", [None, "", "  ", "x\t", "a\x00b", "v\u2028x", "v\x85"]
)
def test_invalid_policy_version(key: str, value: str | None) -> None:
    env = ENV.copy()
    if value is None:
        del env[key]
    else:
        env[key] = value
    with pytest.raises(ValueError) as error:
        GatewayRuntimeSettings.from_env(env)
    assert error.value.args == (key,)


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
        assert runtime.dispatcher.resolve_used_update_types() == [
            "callback_query",
            "message",
        ]
        assert runtime.storage.redis is runtime.redis
        assert isinstance(runtime.storage.key_builder, DefaultKeyBuilder)
        assert runtime.storage.key_builder.prefix == "gateway:fsm"
        assert runtime.storage.state_ttl == runtime.storage.data_ttl == 120
        assert isinstance(runtime.identity_client, HttpIdentityGatewayClient)
        assert isinstance(runtime.profile_client, HttpProfileGatewayClient)
        assert isinstance(runtime.moderator_client, HttpModeratorAdminGatewayClient)
        assert isinstance(runtime.draft_client, HttpListingDraftGatewayClient)
        assert isinstance(runtime.draft_service, ListingDraftInteractionService)
        submission = runtime.submission_client
        assert isinstance(submission, HttpListingSubmissionGatewayClient)
        assert runtime.draft_service._submission is submission
        assert isinstance(
            runtime.listing_moderation_client, HttpListingModerationGatewayClient
        )
        assert isinstance(
            runtime.listing_moderation_service, ListingModerationInteractionService
        )
        routers = [router.name for router in runtime.dispatcher.sub_routers]
        assert isinstance(runtime.dispatcher.fsm.events_isolation, SimpleEventIsolation)
        assert isinstance(
            runtime.listing_lifecycle_client, HttpListingLifecycleGatewayClient
        )
        assert isinstance(
            runtime.listing_lifecycle_service, ListingLifecycleInteractionService
        )
        assert routers.count("admin_listings") == 1
        assert routers == [
            "profile",
            "moderator_admin",
            "owner_listings",
            "drafts",
            "listing_moderation",
            "admin_listings",
            "entry",
        ]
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
    profile = MagicMock(spec=HttpProfileGatewayClient)
    moderator = MagicMock(spec=HttpModeratorAdminGatewayClient)
    draft = MagicMock(spec=HttpListingDraftGatewayClient)
    lifecycle = MagicMock(spec=HttpListingLifecycleGatewayClient)
    listing_moderation = MagicMock(spec=HttpListingModerationGatewayClient)
    submission = MagicMock(spec=HttpListingSubmissionGatewayClient)
    runtime = create_gateway_runtime(
        GatewayRuntimeSettings.from_env(ENV),
        bot=bot,
        redis=redis,
        identity_client=client,
        profile_client=profile,
        moderator_client=moderator,
        draft_client=draft,
        listing_lifecycle_client=lifecycle,
        listing_moderation_client=listing_moderation,
        submission_client=submission,
    )
    assert runtime.bot is bot
    assert runtime.redis is redis
    assert runtime.identity_client is client
    assert runtime.draft_client is draft
    assert runtime.listing_moderation_client is listing_moderation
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
        profile.aclose.assert_awaited_once_with()
        moderator.aclose.assert_awaited_once_with()
        draft.aclose.assert_awaited_once_with()
        submission.aclose.assert_awaited_once_with()
        listing_moderation.aclose.assert_awaited_once_with()
        lifecycle.aclose.assert_awaited_once_with()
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


@pytest.mark.parametrize(
    "send",
    [
        SendMessage(chat_id=123, text="Проверка"),
        SendPhoto(chat_id=123, photo="opaque-file"),
        AnswerCallbackQuery(callback_query_id="callback"),
    ],
)
@pytest.mark.parametrize(
    ("retry_after", "succeeds", "attempts", "sleeps"),
    [
        (3, True, 2, [3, 1]),
        (10, True, 2, [10, 1]),
        (-1, True, 2, [0, 1]),
        (3, False, 2, [3]),
        (11, False, 1, []),
    ],
)
def test_interactive_reply_pacing_and_bounded_retry(
    send: SendMessage | SendPhoto | AnswerCallbackQuery,
    retry_after: int,
    succeeds: bool,
    attempts: int,
    sleeps: list[int],
) -> None:
    async def exercise() -> None:
        runtime = create_gateway_runtime(GatewayRuntimeSettings.from_env(ENV))
        limited = TelegramRetryAfter(
            method=send, message="limited", retry_after=retry_after
        )
        try:
            with (
                patch.object(
                    runtime.bot.session, "make_request", new_callable=AsyncMock
                ) as request,
                patch("asyncio.sleep", new_callable=AsyncMock) as delay,
            ):
                if succeeds:
                    request.side_effect = [limited, True]
                    await runtime.bot(send)
                else:
                    request.side_effect = limited
                    with pytest.raises(TelegramRetryAfter):
                        await runtime.bot(send)
                assert request.await_count == attempts
                expected = (
                    sleeps[:-1]
                    if succeeds and isinstance(send, AnswerCallbackQuery)
                    else sleeps
                )
                assert delay.await_args_list == [call(seconds) for seconds in expected]
        finally:
            await runtime.aclose()

    run(exercise())

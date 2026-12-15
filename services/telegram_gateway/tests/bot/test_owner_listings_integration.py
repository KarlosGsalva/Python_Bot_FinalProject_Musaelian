"""Owner listing journeys through GatewayRuntime and the real Marketplace API."""

import asyncio
from collections.abc import AsyncIterator, Mapping
from contextlib import AbstractAsyncContextManager
from dataclasses import replace
from functools import partial
from pathlib import Path
from runpy import run_path
from typing import Any, Protocol
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import httpx
import pytest
from aiogram.methods import AnswerCallbackQuery, SendMessage
from fastapi import FastAPI
from redis.asyncio import Redis

from telegram_gateway.bot.app import create_gateway_runtime
from telegram_gateway.identity.infrastructure.http_client import (
    HttpIdentityGatewayClient,
)
from telegram_gateway.listings.infrastructure.draft_client import (
    HttpListingDraftGatewayClient,
)
from telegram_gateway.listings.infrastructure.lifecycle_client import (
    HttpListingLifecycleGatewayClient,
)
from telegram_gateway.listings.infrastructure.submission_client import (
    HttpListingSubmissionGatewayClient,
)
from telegram_gateway.listings.moderation_responses import GatewayListingStatus

pytestmark = pytest.mark.anyio
TESTS = Path(__file__).parents[1]
GATEWAY = run_path(str(TESTS / "bot/test_draft_submission.py"))
INTEROP = run_path(str(TESTS / "listings/test_lifecycle_marketplace_interop.py"))
MOD = INTEROP["MODERATION"]
CORE = INTEROP["CORE"]
DRAFTS = run_path(str(INTEROP["TESTS"] / "http/test_drafts_http.py"))
MarketplaceStatus = MOD["ListingStatus"]
BASE = "/api/v1/listings"
BACK = "К объявлению"
CONFIRM = "Подтвердить"
SUBMIT = "Отправить на модерацию"
WITHDRAW = "Отозвать заявку"
UNPUBLISH = "Снять с показа"
REPUBLISH = "Вернуть к показу"
STALE = "Эта кнопка устарела или недоступна."


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


class ListingKey(Protocol):
    @property
    def value(self) -> UUID: ...


class ModerationStore(Protocol):
    listings: Mapping[ListingKey, object]


class OwnerReads(INTEROP["MemoryReads"]):
    def __init__(
        self, lifecycle_store: object, moderation_store: ModerationStore
    ) -> None:
        super().__init__(lifecycle_store)
        self.moderation = moderation_store

    async def list_owner_listings(
        self, owner_user_id: object, *, status: object, limit: int, offset: int
    ) -> tuple[object, ...]:
        self.extra.update(
            (key.value, value) for key, value in self.moderation.listings.items()
        )
        return await super().list_owner_listings(
            owner_user_id, status=status, limit=limit, offset=offset
        )

    def get(self, listing_id: ListingKey) -> object | None:
        return self.moderation.listings.get(listing_id) or super().get(listing_id)


class Transport(httpx.ASGITransport):
    def __init__(self, app: FastAPI, lose: bool) -> None:
        super().__init__(app=app)
        self.lose = lose
        self.requests = []
        self.post_responses = []
        self.closed = False

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        response = await super().handle_async_request(request)
        assert (
            response.headers["X-Correlation-Id"] == request.headers["X-Correlation-Id"]
        )
        self.requests.append(
            (
                request.method,
                request.url.path,
                dict(request.url.params),
                request.content,
            )
        )
        if request.method == "POST":
            self.post_responses.append(await response.aread())
            if self.lose:
                assert response.status_code == 200
                await response.aclose()
                raise httpx.ReadTimeout("Lost response after commit", request=request)
        return response

    async def aclose(self) -> None:
        self.closed = True
        await super().aclose()


class Journey:
    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        *,
        status: str,
        availability: bool = False,
        lose: bool = False,
    ) -> None:
        self.market = market = INTEROP["Marketplace"]()
        self.scenario = scenario = MOD["Scenario"]()
        market.reads = OwnerReads(market.store, scenario.store)
        if availability:
            self.actor = INTEROP["OWNER"].telegram_user_id
            self.key = market.store.listing.listing_id
        else:
            MOD["seed_command_listing"](scenario, status)
            for key, user in scenario.store.users.items():
                market.store.users[key] = scenario.store.users[key] = CORE[
                    "registered"
                ](user.telegram_identity, user.user_id)
            self.actor = scenario.owner
            self.key = MOD["LISTING"]
        self.mod_store = scenario.store
        self.lifecycle_store = market.store
        self.listing_id = self.key.value
        app = self.create_app()
        self.transport = Transport(app, lose)
        self.settings = settings = replace(
            GATEWAY["SETTINGS"],
            marketplace=replace(
                GATEWAY["SETTINGS"].marketplace, service_token=INTEROP["TOKEN"]
            ),
        )
        self.chat = chat = GATEWAY["SubmissionChat"]()
        chat.sender["id"] = chat.chat["id"] = self.actor
        self.storage = GATEWAY["AuditedStorage"]()
        monkeypatch.setattr(
            "telegram_gateway.bot.app.create_fsm_storage", lambda *_: self.storage
        )
        self.sent = []
        chat.session.side_effect = lambda _bot, method, **_: self.sent.append(method)
        client = settings.marketplace
        self.lifecycle_transport = Transport(app, lose)
        self.lifecycle_transport.requests = self.transport.requests
        self.lifecycle_transport.post_responses = self.transport.post_responses
        self.runtime = create_gateway_runtime(
            settings,
            bot=chat.bot,
            redis=MagicMock(spec=Redis),
            identity_client=HttpIdentityGatewayClient(client, transport=self.transport),
            draft_client=HttpListingDraftGatewayClient(
                client, transport=self.transport
            ),
            submission_client=HttpListingSubmissionGatewayClient(
                client, transport=self.transport
            ),
            listing_lifecycle_client=HttpListingLifecycleGatewayClient(
                client, transport=self.lifecycle_transport
            ),
        )
        chat.dispatcher = self.runtime.dispatcher
        chat.state = chat.dispatcher.fsm.get_context(
            bot=chat.bot, chat_id=self.actor, user_id=self.actor
        )

    def draft_uow(self) -> AbstractAsyncContextManager[Any]:
        drafts = {
            key: listing.draft
            for key, listing in self.mod_store.listings.items()
            if listing.status is MarketplaceStatus.DRAFT
        }
        return DRAFTS["memory_listings"](
            self.scenario.identity_uow(), DRAFTS["memory_catalog"](()), drafts
        )

    def create_app(self) -> FastAPI:
        scenario, now = self.scenario, MOD["NOW"]
        limiter = MOD["PreventiveRateLimitService"](scenario.rate_store)
        return MOD["create_app"](
            settings=MOD["MarketplaceHttpSettings"](INTEROP["TOKEN"], CORE["VERSIONS"]),
            identity_service=MOD["IdentityService"](
                scenario.identity_uow,
                user_id_factory=lambda: MOD["UserId"](uuid4()),
                clock=lambda: now,
                rate_limiter=limiter,
            ),
            uow_factory=scenario.identity_uow,
            readiness_check=AsyncMock(),
            listing_uow_factory=self.draft_uow,
            listing_read_service=INTEROP["READS"]["ListingReadService"](
                self.market.read_uow
            ),
            submission_service=MOD["ListingSubmissionService"](
                scenario.submission_uow,
                clock=lambda: now,
                submission_id_factory=lambda: MOD["SubmissionId"](uuid4()),
                rate_limiter=limiter,
            ),
            moderation_service=MOD["ListingModerationService"](
                partial(MOD["moderation_adapters"]["MemoryUnitOfWork"], scenario.store),
                clock=lambda: now,
                decision_id_factory=lambda: MOD["ModerationDecisionId"](uuid4()),
            ),
            lifecycle_service=self.lifecycle_store.service(),
        )

    async def open(self) -> None:
        await self.chat.click(token=f"olst:open:{self.listing_id.hex}")

    @property
    def posts(self) -> list[str]:
        return [
            path for method, path, _, _ in self.transport.requests if method == "POST"
        ]


@pytest.fixture
async def journey(
    monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> AsyncIterator[Journey]:
    journey = Journey(monkeypatch, **request.param)
    try:
        yield journey
    finally:
        await journey.runtime.aclose()
        assert journey.lifecycle_transport.closed


@pytest.mark.parametrize("journey", [{"status": "draft"}], indirect=True)
async def test_real_owner_hub_pagination_filter_and_editor_back(
    journey: Journey,
) -> None:
    chat = journey.chat
    owner = journey.mod_store.listings[journey.key].owner_user_id
    summaries = [
        journey.market.reads.add(
            number, GatewayListingStatus.REJECTED, days=8, owner=owner
        )
        for number in range(510, 516)
    ]
    await chat.click(token="nav:my_listings")
    callbacks = [
        button.callback_data
        for row in chat.reply.reply_markup.inline_keyboard
        for button in row
        if button.callback_data.startswith("olst:open:")
    ]
    assert callbacks == [f"olst:open:{key.hex}" for key in reversed(summaries[1:])]
    await chat.click(label="Вперёд")
    assert "Назад" in chat.buttons and "Вперёд" not in chat.buttons
    await chat.click(label="Черновики")
    await chat.click(token=chat.buttons["[Черновик] Camera kit"])
    await chat.click(label="Редактировать")
    await chat.click(token="drf:act:back_to_drafts")
    assert chat.buttons["Обновить"] == "olst:list:all:0"
    assert [
        (method, path, params) for method, path, params, _ in journey.transport.requests
    ] == [
        ("GET", BASE, {"limit": "5", "offset": "0"}),
        ("GET", BASE, {"limit": "5", "offset": "5"}),
        ("GET", BASE, {"status": "DRAFT", "limit": "5", "offset": "0"}),
        ("GET", f"{BASE}/{journey.listing_id}", {}),
        ("GET", f"{BASE}/{journey.listing_id}", {}),
        ("GET", BASE, {"limit": "5", "offset": "0"}),
    ]


@pytest.mark.parametrize(
    "journey", [{"status": "pending"}, {"status": "rejected"}], indirect=True
)
async def test_real_withdraw_and_resubmit_or_resubmit_rejection(
    journey: Journey, caplog: pytest.LogCaptureFixture
) -> None:
    chat, store = journey.chat, journey.mod_store
    original = store.listings[journey.key].status
    caplog.set_level("INFO", logger="telegram_gateway")
    await journey.open()
    if original is MarketplaceStatus.PENDING_MODERATION:
        await chat.click(label=WITHDRAW)
        assert "текущую активную заявку" in chat.reply.text
        await chat.click(label=CONFIRM)
        assert "Активная заявка отозвана" in chat.reply.text
        assert store.listings[journey.key].status is MarketplaceStatus.DRAFT
        await chat.click(label=BACK)
    else:
        assert chat.buttons["Редактировать"] == f"olst:edit:{journey.listing_id.hex}"
    await chat.click(label=SUBMIT)
    assert "Отправить на модерацию <b>Camera kit</b>?" in chat.reply.text
    token = chat.buttons[CONFIRM].split(":")[-1]
    await chat.click(label=CONFIRM)
    listing = store.listings[journey.key]
    assert (
        listing.status is MarketplaceStatus.PENDING_MODERATION
        and not listing.is_public_eligible
    )
    assert store.submissions[listing.active_submission_id].is_public is False
    assert len(store.submissions) == 2
    assert store.commits == (
        2 if original is MarketplaceStatus.PENDING_MODERATION else 1
    )
    target = f"{BASE}/{journey.listing_id}"
    assert journey.posts == (
        [target + "/submissions/withdraw"] if store.commits == 2 else []
    ) + [target + "/submissions"]
    assert all(path.startswith(target) for _, path, _, _ in journey.transport.requests)
    assert chat.buttons[BACK] == f"olst:open:{journey.listing_id.hex}"
    messages = [method for method in journey.sent if isinstance(method, SendMessage)]
    visible = "\n".join(message.text for message in messages)
    for secret in (
        MOD["LATITUDE"],
        MOD["LONGITUDE"],
        journey.settings.bot_token,
        INTEROP["TOKEN"],
    ):
        assert secret not in repr((messages, journey.storage.writes, caplog.text))
    assert token not in repr((visible, journey.transport.requests, caplog.text))
    assert journey.storage.writes[-2:] == [None, {}]


@pytest.mark.parametrize(
    "journey", [{"status": "approved", "availability": True}], indirect=True
)
async def test_real_unpublish_republish_and_restriction(journey: Journey) -> None:
    chat, store = journey.chat, journey.lifecycle_store
    await journey.open()
    await chat.click(label=UNPUBLISH)
    await chat.click(label=CONFIRM)
    assert not store.listing.is_active and "Показ отключён" in chat.reply.text
    await chat.click(label=BACK)
    await chat.click(label=REPUBLISH)
    await chat.click(label=CONFIRM)
    assert store.commit_count == 2 and store.listing.is_public_eligible
    assert "Показ включён" in chat.reply.text and BACK in chat.buttons
    assert all(
        b'"changed":true' in response for response in journey.transport.post_responses
    )
    store.listing = CORE["approved"](active=False, restricted=True)
    await chat.click(label=BACK)
    assert (
        REPUBLISH not in chat.buttons and "Ограничение препятствует" in chat.reply.text
    )


@pytest.mark.parametrize("journey", [{"status": "pending"}], indirect=True)
async def test_concurrent_duplicate_confirmation_commits_once(journey: Journey) -> None:
    chat = journey.chat
    await journey.open()
    await chat.click(label=WITHDRAW)
    confirm = chat.buttons[CONFIRM]
    journey.sent.clear()
    await asyncio.gather(chat.feed(callback=confirm), chat.feed(callback=confirm))
    assert journey.mod_store.commits == len(journey.posts) == 1
    assert [
        method.text
        for method in journey.sent
        if isinstance(method, AnswerCallbackQuery)
    ] == [None, STALE]
    assert await chat.state.get_state() is None and await chat.state.get_data() == {}


@pytest.mark.parametrize(
    "journey",
    [
        {"status": "pending", "lose": True},
        {"status": "approved", "availability": True, "lose": True},
    ],
    indirect=True,
)
async def test_lost_response_after_commit_never_replays(journey: Journey) -> None:
    chat = journey.chat
    await journey.open()
    await chat.click(label=UNPUBLISH if UNPUBLISH in chat.buttons else WITHDRAW)
    confirm = chat.buttons[CONFIRM]
    await chat.click(token=confirm)
    assert "Не удалось подтвердить результат действия" in chat.reply.text
    assert "Обновите список объявлений" in chat.reply.text
    assert journey.mod_store.commits + journey.lifecycle_store.commit_count == 1
    assert await chat.state.get_state() is None and await chat.state.get_data() == {}
    assert await chat.click(token=confirm) == STALE
    assert len(journey.posts) == 1
